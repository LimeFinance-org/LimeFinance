#!/usr/bin/env python3
"""V157: fixed, causal funding-rate residual probe for the strict 10m route.

The execution policy is frozen to V93: BTCUSDT/ETHUSDT only, one global
10-minute order at a time, wait for settlement, and at most five total
attempts.  V157 adds no new horizon and no new retry route.  It trains a
14-day HistGB model on exactly two funding features and mixes its probability
into the frozen V93 probability at a predeclared 10% weight.

Funding rows are joined by exact symbol at ``event_time - 5 minutes`` with a
12-hour tolerance.  Thus a funding record stamped at the signal time cannot
be used by the signal.  The candidate is audited with V156's strict
settlement simulator; a campaign that is still open at the end of a segment
is incomplete, not a success.

This is one fixed causal probe, not a search over funding features, weights,
thresholds, or state-machine variants.  The baseline is retained unless all
validation halves, old OOS, and the recent window preserve capacity and
five-wrong/incomplete protection and show a strict improvement.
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


RESULTS_DIR = MODULE_DIR / "results_v157"
FUNDING_DIR = MODULE_DIR / "data_funding_rate_v157"
HORIZON = 10
WINDOW_DAYS = 14
FUNDING_WEIGHT = 0.10
BASE_WEIGHT = 1.0 - FUNDING_WEIGHT
ASOF_GUARD_MINUTES = 5
ASOF_TOLERANCE_HOURS = 12
TARGET_INITIAL_PER_DAY = 40.0
SYMBOLS = ("BTCUSDT", "ETHUSDT")

# Frozen before evaluating this probe.  The level and one 8-hour change are
# intentionally the complete funding feature set.
FUNDING_FEATURES = ("funding_rate_last", "funding_rate_delta_1")

POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)


def _read_funding_file(symbol: str) -> pd.DataFrame:
    path = FUNDING_DIR / f"{symbol}_funding_rate.csv"
    if not path.exists():
        raise FileNotFoundError(path)
    usecols = ["symbol", "funding_time", "funding_rate"]
    frame = pd.read_csv(path, usecols=usecols)
    if frame["symbol"].astype(str).ne(symbol).any():
        raise RuntimeError(f"funding symbol mismatch in {path}: expected {symbol}")
    frame["funding_time"] = pd.to_datetime(
        frame["funding_time"], utc=True, format="mixed"
    )
    frame["funding_rate"] = pd.to_numeric(frame["funding_rate"], errors="coerce")
    frame = (
        frame.sort_values("funding_time")
        .drop_duplicates("funding_time", keep="last")
        .reset_index(drop=True)
    )
    if frame["funding_rate"].isna().any():
        raise RuntimeError(f"missing funding rates in {path}")
    frame["funding_rate_last"] = frame["funding_rate"]
    frame["funding_rate_delta_1"] = frame["funding_rate"].diff()
    return frame[["funding_time", *FUNDING_FEATURES]]


def _attach_funding(events: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Attach exact-symbol funding snapshots without future information."""

    pieces: list[pd.DataFrame] = []
    availability: dict[str, dict] = {}
    for symbol in SYMBOLS:
        funding = _read_funding_file(symbol)
        availability[symbol] = {
            "rows": int(len(funding)),
            "start": funding["funding_time"].min().isoformat(),
            "end": funding["funding_time"].max().isoformat(),
        }
        part = events[events["symbol"].eq(symbol)].copy()
        part["event_time"] = pd.to_datetime(part["event_time"], utc=True)
        part["funding_asof_time"] = part["event_time"] - pd.Timedelta(
            minutes=ASOF_GUARD_MINUTES
        )
        joined = pd.merge_asof(
            part.sort_values("funding_asof_time"),
            funding.sort_values("funding_time"),
            left_on="funding_asof_time",
            right_on="funding_time",
            direction="backward",
            tolerance=pd.Timedelta(hours=ASOF_TOLERANCE_HOURS),
        )
        joined["funding_age_minutes"] = (
            joined["funding_asof_time"] - joined["funding_time"]
        ).dt.total_seconds() / 60.0
        pieces.append(joined)
    output = pd.concat(pieces, ignore_index=True).sort_values(
        ["event_time", "symbol"]
    ).reset_index(drop=True)
    missing = {feature: int(output[feature].isna().sum()) for feature in FUNDING_FEATURES}
    if any(missing.values()):
        raise RuntimeError(f"funding features missing after causal join: {missing}")
    availability["joined_events"] = int(len(output))
    availability["missing_feature_values"] = missing
    availability["latest_asof_time"] = output["funding_asof_time"].max().isoformat()
    availability["latest_funding_time"] = output["funding_time"].max().isoformat()
    return output, availability


def _funding_predictions(
    events: pd.DataFrame,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> pd.DataFrame:
    frame = events[events["horizon_minutes"].eq(HORIZON)].copy()
    return v62._dynamic_predictions(
        frame,
        list(FUNDING_FEATURES),
        start,
        end,
        "hist",
        WINDOW_DAYS,
    )


def _blend_with_base(base_frame: pd.DataFrame, funding_frame: pd.DataFrame) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    output = base_frame.copy().sort_values(keys).reset_index(drop=True)
    funding = funding_frame[keys + ["p_up"]].rename(
        columns={"p_up": "p_up_funding_only"}
    )
    output = output.merge(funding, on=keys, how="inner", validate="one_to_one")
    p_up = BASE_WEIGHT * output["p_up__blend_candidate"].astype(float) + FUNDING_WEIGHT * output[
        "p_up_funding_only"
    ].astype(float)
    output["p_up__blend_candidate"] = p_up
    output["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
    output["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
    return output.drop(columns=["p_up_funding_only"]).sort_values(keys).reset_index(drop=True)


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


def _strict_simulate(frame: pd.DataFrame, with_routes: bool = False):
    """Use the strict V156 10m state machine with no auxiliary horizon."""

    return v156._simulate(
        frame,
        _empty_auxiliary(),
        POLICY,
        0.54,
        "baseline_10m",
        with_routes=with_routes,
    )


def _public(stats: dict) -> dict:
    return {key: value for key, value in stats.items() if key != "audit"}


def _ranges(
    baseline_old: pd.DataFrame,
    recent_manifest: dict,
    original_split,
) -> dict[str, tuple[pd.Timestamp, pd.Timestamp]]:
    return {
        "validation": (original_split.train_end, original_split.validation_end),
        "old": (
            original_split.validation_end,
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

    baseline_validation, baseline_old = v92._load_frames()
    baseline_recent = pd.read_csv(
        v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"]
    )
    for frame in (baseline_validation, baseline_old, baseline_recent):
        frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)

    print(json.dumps({"status": "build_extended_events"}), flush=True)
    events = v94._build_events()
    events, funding_meta = _attach_funding(events)
    base_events = events[events["event_time"].le(baseline_old["event_time"].max())]
    original_split = v35.base.make_split(base_events)
    recent_manifest = json.loads(
        (MODULE_DIR / "data_recent" / "manifest_recent.json").read_text(encoding="utf-8")
    )
    ranges = _ranges(baseline_old, recent_manifest, original_split)

    bases = {
        "validation": baseline_validation,
        "old": baseline_old,
        "recent": baseline_recent,
    }
    blended: dict[str, pd.DataFrame] = {}
    for segment, (start, end) in ranges.items():
        print(json.dumps({"status": "fit_funding_only", "segment": segment}), flush=True)
        funding = _funding_predictions(events, start, end)
        blended[segment] = _blend_with_base(bases[segment], funding)

    baseline_first, baseline_second = v92._split_validation(baseline_validation)
    candidate_first, candidate_second = v92._split_validation(blended["validation"])
    baseline_segments = {
        "validation_first": baseline_first,
        "validation_second": baseline_second,
        "old": baseline_old,
        "recent": baseline_recent,
    }
    candidate_segments = {
        "validation_first": candidate_first,
        "validation_second": candidate_second,
        "old": blended["old"],
        "recent": blended["recent"],
    }

    baseline_stats: dict[str, dict] = {}
    candidate_stats: dict[str, dict] = {}
    for segment, frame in candidate_segments.items():
        candidate_stats[segment], audit = _strict_simulate(frame, with_routes=True)
        audit.insert(0, "configuration", "funding_rate_residual_v157")
        audit.to_csv(
            RESULTS_DIR / f"signal_audit_{segment}_v157.csv",
            index=False,
            encoding="utf-8-sig",
        )
        baseline_stats[segment], _ = _strict_simulate(baseline_segments[segment])

    for segment, frame in blended.items():
        frame.to_csv(
            RESULTS_DIR / f"predictions_{segment}_v157.csv",
            index=False,
            encoding="utf-8-sig",
        )

    capacity_ok = all(
        candidate_stats[segment]["initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
        for segment in candidate_stats
    )
    no_worse = all(
        candidate_stats[segment][key] <= baseline_stats[segment][key]
        for segment in candidate_stats
        for key in ("failed_campaigns", "incomplete_campaigns")
    )
    strict = any(
        candidate_stats[segment][key] < baseline_stats[segment][key]
        for segment in candidate_stats
        for key in ("failed_campaigns", "incomplete_campaigns")
    )
    guard = bool(capacity_ok and no_worse and strict)
    promoted = "funding_rate_residual_v157" if guard else "baseline_v93"

    rows: list[dict] = []
    for configuration, values in (
        ("funding_rate_residual_v157", candidate_stats),
        ("baseline_v93", baseline_stats),
    ):
        row = {
            "configuration": configuration,
            "fixed_base_weight": BASE_WEIGHT,
            "fixed_funding_weight": FUNDING_WEIGHT,
        }
        for segment, stats in values.items():
            row.update({f"{segment}_{key}": value for key, value in _public(stats).items()})
        rows.append(row)
    frontier = pd.DataFrame(rows)
    frontier["promoted"] = frontier["configuration"].eq(promoted).astype(int)
    frontier.to_csv(
        RESULTS_DIR / "funding_rate_frontier_v157.csv",
        index=False,
        encoding="utf-8-sig",
    )

    report_rows = pd.DataFrame(
        [
            {"configuration": configuration, "segment": segment, **_public(values[segment])}
            for configuration, values in (
                ("funding_rate_residual_v157", candidate_stats),
                ("baseline_v93", baseline_stats),
            )
            for segment in values
        ]
    )
    report = [
        "# 精确合约资金费率残差探针 V157",
        "",
        "只使用 exact symbol 的 BTCUSDT/ETHUSDT USD-M fundingRate；事件前5分钟 backward as-of 对齐，固定14天 HistGB子模型，仅以10%混入V93概率。V93门槛、同向门控、10m周期、等待结算和最多5笔总尝试全部冻结。",
        "",
        f"严格结算外层保护：`{'PASS' if guard else 'FAIL'}`；当前保留：`{promoted}`。容量保护={capacity_ok}，五连错/未完成不变差={no_worse}，严格改善={strict}。",
        "",
        report_rows.to_markdown(index=False, floatfmt=".4f"),
        "",
        "资金费率数据清单：`data_funding_rate_v157/manifest_v157.json`；逐战役审计：`signal_audit_*_v157.csv`。",
        "",
        "该探针没有在旧OOS或近期窗口扫描特征、权重或门槛；未通过外层保护时不替换V93，也不能据此承诺未来五笔内100%命中。",
    ]
    (RESULTS_DIR / "REPORT_V157.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v157.json").write_text(
        json.dumps(
            {
                "horizon_minutes": HORIZON,
                "max_total_attempts": 5,
                "max_topups": 4,
                "target_initial_signals_per_day": TARGET_INITIAL_PER_DAY,
                "fixed_base_weight": BASE_WEIGHT,
                "fixed_funding_weight": FUNDING_WEIGHT,
                "funding_features": list(FUNDING_FEATURES),
                "asof_guard_minutes": ASOF_GUARD_MINUTES,
                "asof_tolerance_hours": ASOF_TOLERANCE_HOURS,
                "window_days": WINDOW_DAYS,
                "funding_source_meta": funding_meta,
                "ranges": {name: [start.isoformat(), end.isoformat()] for name, (start, end) in ranges.items()},
                "guard": {
                    "capacity_ok": capacity_ok,
                    "no_worse": no_worse,
                    "strict_improvement": strict,
                    "promoted": promoted,
                },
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
                "strict_improvement": strict,
                "candidate_stats": {name: _public(stats) for name, stats in candidate_stats.items()},
                "baseline_stats": {name: _public(stats) for name, stats in baseline_stats.items()},
                "results_dir": str(RESULTS_DIR),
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
