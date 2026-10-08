#!/usr/bin/env python3
"""V163: use causal 30m/60m probabilities as fixed 10m features.

Only 10m contracts are executed.  The V93 10m probability is blended with
causal rolling 30m and 60m model probabilities using a predeclared 80/10/10
weight.  Initial thresholds, same-direction gate, retry direction and the
strict five-total-attempt controller remain unchanged.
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

import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_rolling_optimizer_v62 as v62  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402
import sequential_10m_cross_horizon_retry_v156 as v156  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v163"
TARGET_INITIAL_PER_DAY = 40.0
STEP_DAYS = 14
BASE_WEIGHT = 0.80
AUX_WEIGHT = 0.10
HORIZONS = (30, 60)

POLICY = next(
    policy
    for policy in v92.POLICIES
    if policy["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)


def _live_aux_predictions(events: pd.DataFrame, horizon: int, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """Predict every observable event, including the current tail.

    Evaluation labels are never read; only completed labels strictly before a
    rolling cutoff enter training.  Including the tail is necessary because a
    60m model can issue a probability before its own future label settles.
    """
    source = events[events["horizon_minutes"].eq(horizon)].copy()
    parts: list[pd.DataFrame] = []
    cursor = pd.Timestamp(start)
    while cursor < end:
        block_end = min(cursor + pd.Timedelta(days=STEP_DAYS), end)
        label_end = source["event_time"] + pd.Timedelta(minutes=horizon)
        train = source[
            source["event_time"].lt(cursor)
            & label_end.le(cursor)
            & source["event_time"].ge(cursor - pd.Timedelta(days=14))
        ].copy()
        evaluation = source[
            source["event_time"].ge(cursor)
            & source["event_time"].lt(block_end)
        ].copy()
        if train.empty or evaluation.empty or train["label"].nunique() < 2:
            cursor = block_end
            continue
        model = v62._make_estimator("hist")
        model.fit(train[v21.FEATURE_COLUMNS], train["label"].astype(int))
        p_up = model.predict_proba(evaluation[v21.FEATURE_COLUMNS])[:, 1]
        output = evaluation[["event_time", "symbol"]].copy()
        output["p_up"] = p_up
        parts.append(output)
        cursor = block_end
    if not parts:
        raise RuntimeError(f"no auxiliary predictions for {horizon}m")
    return pd.concat(parts, ignore_index=True).drop_duplicates(
        ["event_time", "symbol"], keep="last"
    )


def _base(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    return output.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _blend(base: pd.DataFrame, aux: pd.DataFrame) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    output = _base(base).merge(aux, on=keys, how="left", validate="one_to_one")
    output = output.sort_values(keys).reset_index(drop=True)
    # A longer-horizon model can have a valid as-of probability even when its
    # own future label is not yet settled at the tail.  Carry the last model
    # score forward within each asset; this is causal and avoids discarding
    # otherwise-complete 10m campaigns solely because the audit ends early.
    for column in ("p_up_30", "p_up_60"):
        output[column] = output.groupby("symbol", sort=False)[column].ffill()
    if output[["p_up_30", "p_up_60"]].isna().any().any():
        missing = int(output[["p_up_30", "p_up_60"]].isna().any(axis=1).sum())
        raise RuntimeError(f"missing higher-timeframe scores: {missing}")
    p10 = output["p_up__blend_candidate"].astype(float)
    p_up = BASE_WEIGHT * p10 + AUX_WEIGHT * output["p_up_30"] + AUX_WEIGHT * output["p_up_60"]
    output["p_up__blend_candidate"] = p_up
    output["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
    output["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
    return output


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, old_oos = v92._load_frames()
    recent = pd.read_csv(
        v94.RESULTS_DIR / "predictions_recent_v94.csv",
        parse_dates=["event_time"],
    )
    validation = _base(validation)
    old_oos = _base(old_oos)
    recent = _base(recent)
    recent_meta = json.loads(v94.RECENT_MANIFEST.read_text(encoding="utf-8"))
    start = validation["event_time"].min()
    end = pd.Timestamp(recent_meta["end_time_utc"])

    events = v156._build_auxiliary_events()
    aux_parts = []
    for horizon in HORIZONS:
        prediction = _live_aux_predictions(events, horizon, start, end)
        prediction = prediction.rename(columns={"p_up": f"p_up_{horizon}"})
        aux_parts.append(prediction)
    aux = aux_parts[0].merge(aux_parts[1], on=["event_time", "symbol"], how="inner", validate="one_to_one")

    validation_first, validation_second = v92._split_validation(validation)
    base_segments = {
        "validation_first": validation_first,
        "validation_second": validation_second,
        "old_oos": old_oos,
        "recent": recent,
    }
    candidate_segments = {
        name: _blend(frame, aux)
        for name, frame in base_segments.items()
    }

    rows: list[dict] = []
    for segment in base_segments:
        base_stats, _ = v92._simulate(base_segments[segment], POLICY)
        candidate_stats, audit = v92._simulate(candidate_segments[segment], POLICY, with_routes=True)
        row = {"configuration": "baseline_v93", "segment": segment, **_prefix("", base_stats)}
        row.update({"configuration": "higher_tf_blend_v163", "segment": segment})
        row.update(_prefix("", candidate_stats))
        # Keep the baseline beside the candidate with explicit prefixes for
        # the report and promotion gate.
        row = {"configuration": "higher_tf_blend_v163", "segment": segment, **_prefix("candidate", candidate_stats), **_prefix("baseline", base_stats)}
        rows.append(row)
        audit.insert(0, "configuration", "higher_tf_blend_v163")
        audit.to_csv(RESULTS_DIR / f"signal_audit_{segment}_v163.csv", index=False, encoding="utf-8-sig")

    comparison = pd.DataFrame(rows)
    segment_names = tuple(base_segments)
    candidate = {
        segment: v92._simulate(candidate_segments[segment], POLICY)[0]
        for segment in segment_names
    }
    baseline = {
        segment: v92._simulate(base_segments[segment], POLICY)[0]
        for segment in segment_names
    }
    capacity_ok = all(candidate[s]["initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY for s in segment_names)
    no_worse = all(
        candidate[s]["failed_campaigns"] <= baseline[s]["failed_campaigns"]
        and candidate[s]["incomplete_campaigns"] <= baseline[s]["incomplete_campaigns"]
        for s in segment_names
    )
    strict_improvement = any(candidate[s]["failed_campaigns"] < baseline[s]["failed_campaigns"] for s in segment_names)
    promoted = "higher_tf_blend_v163" if capacity_ok and no_worse and strict_improvement else "baseline_v93"
    comparison.to_csv(RESULTS_DIR / "higher_tf_frontier_v163.csv", index=False, encoding="utf-8-sig")
    report = [
        "# 严格10m高周期概率特征 V163",
        "",
        "只执行10m合约；将因果30m/60m方向概率固定按10m 80% + 30m 10% + 60m 10%混合。初始门槛、同向门控、补仓方向和最多5笔状态机不变。",
        f"外层保护：容量={capacity_ok}；失败/未完成不变差={no_worse}；严格改善={strict_improvement}；实际保留：`{promoted}`。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "30m/60m只作为10m特征，不作为下单周期；所有高周期训练标签均在滚动截止时刻之前完成。",
    ]
    (RESULTS_DIR / "REPORT_V163.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v163.json").write_text(
        json.dumps(
            {
                "horizon_minutes_executed": 10,
                "auxiliary_horizons_as_features": list(HORIZONS),
                "base_weight": BASE_WEIGHT,
                "aux_weight_each": AUX_WEIGHT,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": 5,
                "max_topups": 4,
                "capacity_ok": bool(capacity_ok),
                "no_worse": bool(no_worse),
                "strict_improvement": bool(strict_improvement),
                "promoted": promoted,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(json.dumps({"status": "PASS", "capacity_ok": capacity_ok, "no_worse": no_worse, "strict_improvement": strict_improvement, "promoted": promoted, "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, default=str), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
