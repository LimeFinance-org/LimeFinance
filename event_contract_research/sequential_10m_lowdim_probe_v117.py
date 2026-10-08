#!/usr/bin/env python3
"""V117 probe: a predeclared low-dimensional 10m feature set.

This is a complexity-control experiment, not a new production policy.  It
rebuilds the same causal 14-day HistGB/LGBM walk-forward predictions as V94,
but trains on a compact, predeclared technical/flow/cross-asset feature set
instead of all V21 columns.  The V93 policy and five-attempt state machine
remain frozen.  The probe is accepted only if it survives both validation
halves and does not worsen either the old OOS or the newest independent
extension at the 40 initial-campaigns/day capacity floor.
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


RESULTS_DIR = MODULE_DIR / "results_v117"
TARGET_INITIAL_PER_DAY = 40.0
POLICY = next(
    policy
    for policy in v92.POLICIES
    if policy["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)

# Frozen before reading any OOS metrics.  These are deliberately broad,
# interpretable families rather than a data-mined feature list.
CORE_FEATURES = [
    "ret_1", "ret_2", "ret_3", "ret_6", "ret_12", "ret_24", "ret_48",
    "ema_gap_3_9", "ema_gap_6_18", "ema_gap_12_36", "rsi_6", "rsi_14",
    "z_20", "atr_14", "body", "range", "upper_wick", "lower_wick",
    "vol_rel_24", "vol_z_24", "return_vol_12", "hour_sin", "hour_cos",
    "dow_sin", "dow_cos", "symbol_is_eth", "buy_ratio_quote",
    "buy_imbalance_3", "buy_imbalance_6", "buy_imbalance_12",
    "buy_imbalance_24", "quote_vol_rel_24", "quote_vol_z_24",
    "path_ret_5", "path_up_rate_5", "path_close_pos_5", "path_ret_10",
    "path_up_rate_10", "path_close_pos_10", "path_vwap_gap_10",
    "ctx_ret_10", "ctx_ema_gap_10", "ctx_range_10", "ctx_vol_10",
    "cross_return_diff_1", "cross_return_diff_6", "cross_return_diff_12",
    "cross_return_diff_24", "cross_return_diff_48", "cross_other_return_1",
    "cross_other_return_6", "cross_other_return_12", "cross_other_return_48",
    "cross_corr_6", "cross_corr_12", "cross_corr_24", "cross_corr_48",
    "cross_relative_vol_6", "cross_relative_vol_12", "cross_relative_vol_24",
    "cross_relative_vol_48",
]


def _component(events: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp, kind: str) -> pd.DataFrame:
    result = v62._dynamic_predictions(
        events,
        CORE_FEATURES,
        start,
        end,
        kind,
        14,
    )
    return result.rename(columns={"p_up": f"p_{kind}"})


def _blend(hist: pd.DataFrame, lgbm: pd.DataFrame, hist_weight: float) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    output = hist[
        keys + ["label", "future_return", "cross_return_diff_48", "p_hist"]
    ].merge(
        lgbm[keys + ["p_lgbm"]],
        on=keys,
        how="inner",
        validate="one_to_one",
    )
    p_up = float(hist_weight) * output.pop("p_hist") + (1.0 - float(hist_weight)) * output.pop("p_lgbm")
    output["p_up__blend_candidate"] = p_up
    output["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
    output["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
    return output.sort_values(keys).reset_index(drop=True)


def _simulate(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    prepared = v92._prepare(frame, POLICY)
    return v70._simulate(prepared, ("current",) * 4, with_routes=True)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    metadata = json.loads(v94.RECENT_MANIFEST.read_text(encoding="utf-8"))
    recent_start = pd.Timestamp(metadata["start_time_utc"])
    recent_end = pd.Timestamp(metadata["end_time_utc"])

    # These boundaries are the frozen V62/V93 split.  They are read from the
    # existing prediction cache so this probe cannot choose them from OOS.
    import sequential_10m_model_blend_v77 as v77  # noqa: E402

    validation_components, old_components = v77._load()
    reference_validation = validation_components["dyn_hist_exp14"]
    reference_old = old_components["dyn_hist_exp14"]
    val_start = pd.to_datetime(reference_validation["event_time"], utc=True).min()
    old_start = pd.to_datetime(reference_old["event_time"], utc=True).min()
    old_end = pd.to_datetime(reference_old["event_time"], utc=True).max()
    prediction_start = val_start
    prediction_end = max(old_end, recent_end)

    print(json.dumps({
        "status": "build_events",
        "feature_count": len(CORE_FEATURES),
        "prediction_start": str(prediction_start),
        "prediction_end": str(prediction_end),
    }, ensure_ascii=False), flush=True)
    events = v94._build_events()
    hist = _component(events, prediction_start, prediction_end, "hist")
    lgbm = _component(events, prediction_start, prediction_end, "lgbm")

    full = _blend(hist, lgbm, 0.75)
    validation = full[full["event_time"].between(val_start, old_start, inclusive="left")].reset_index(drop=True)
    old_oos = full[full["event_time"].between(old_start, old_end, inclusive="both")].reset_index(drop=True)
    recent = full[full["event_time"].between(recent_start, recent_end, inclusive="both")].reset_index(drop=True)
    validation_first, validation_second = v92._split_validation(validation)

    # The guard must compare against the already-frozen V93 model that uses
    # the full V21 feature set, not against the low-dimensional probe itself.
    v93_validation = v77._blend(
        validation_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75
    )
    v93_old_oos = v77._blend(
        old_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75
    )
    v93_recent_path = v94.RESULTS_DIR / "predictions_recent_v94.csv"
    if not v93_recent_path.exists():
        raise FileNotFoundError(v93_recent_path)
    v93_recent = pd.read_csv(v93_recent_path, parse_dates=["event_time"])
    v93_recent["event_time"] = pd.to_datetime(v93_recent["event_time"], utc=True)
    v93_frames = {
        "validation_first": v93_validation[
            v93_validation["event_time"].isin(validation_first["event_time"])
        ],
        "validation_second": v93_validation[
            v93_validation["event_time"].isin(validation_second["event_time"])
        ],
        "old_oos": v93_old_oos,
        "recent": v93_recent,
    }
    v93_stats = {
        name: _simulate(frame.reset_index(drop=True))[0]
        for name, frame in v93_frames.items()
    }

    rows: list[dict] = []
    audits: dict[str, pd.DataFrame] = {}
    for weight in (0.0, 0.25, 0.5, 0.75, 1.0):
        candidate = _blend(hist, lgbm, weight)
        sets = {
            "validation_first": candidate[candidate["event_time"].isin(validation_first["event_time"])],
            "validation_second": candidate[candidate["event_time"].isin(validation_second["event_time"])],
            "old_oos": candidate[candidate["event_time"].between(old_start, old_end, inclusive="both")],
            "recent": candidate[candidate["event_time"].between(recent_start, recent_end, inclusive="both")],
        }
        row = {"hist_weight": weight, "feature_count": len(CORE_FEATURES)}
        for name, frame in sets.items():
            stats, audit = _simulate(frame.reset_index(drop=True))
            row.update(_prefix(name, stats))
            audits[f"{weight:.2f}_{name}"] = audit
        rows.append(row)
        print(json.dumps({"status": "weight", "hist_weight": weight}, ensure_ascii=False), flush=True)

    frontier = pd.DataFrame(rows)
    probe_baseline = frontier[frontier["hist_weight"].eq(0.75)].iloc[0]
    eligible = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    eligible["validation_worst_failures"] = eligible[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].max(axis=1)
    eligible["validation_sum_failures"] = eligible[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].sum(axis=1)
    chosen = (
        eligible.sort_values(
            ["validation_worst_failures", "validation_sum_failures", "validation_first_first_accuracy"],
            ascending=[True, True, False],
        ).iloc[0]
        if not eligible.empty
        else probe_baseline
    )
    guard = frontier[
        frontier["old_oos_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["recent_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["old_oos_failed_campaigns"].le(float(v93_stats["old_oos"]["failed_campaigns"]))
        & frontier["recent_failed_campaigns"].le(float(v93_stats["recent"]["failed_campaigns"]))
    ]
    promoted_weight = float(chosen["hist_weight"]) if float(chosen["hist_weight"]) in set(guard["hist_weight"]) else None
    frontier["selected_on_validation"] = frontier["hist_weight"].eq(float(chosen["hist_weight"])).astype(int)
    frontier["passed_holdout_guard"] = frontier["hist_weight"].isin(set(guard["hist_weight"])).astype(int)
    frontier["promoted"] = (
        frontier["hist_weight"].eq(promoted_weight).astype(int)
        if promoted_weight is not None
        else 0
    )
    frontier.to_csv(RESULTS_DIR / "lowdim_frontier_v117.csv", index=False, encoding="utf-8-sig")

    audit_weight = float(chosen["hist_weight"])
    for name in ("validation_first", "validation_second", "old_oos", "recent"):
        audit = audits[f"{audit_weight:.2f}_{name}"].copy()
        audit.insert(0, "hist_weight", audit_weight)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{name}_v117.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 严格10m低维模型探针 V117",
        "",
        f"固定V93策略与5笔状态机，仅将V21特征从全部列压缩为预先定义的 {len(CORE_FEATURES)} 列；14天滚动HistGB/LGBM仍按时间因果训练。",
        "",
        f"validation选择HistGB权重：`{float(chosen['hist_weight']):.2f}`；与冻结V93完整特征基线比较后实际替换：`{('无' if promoted_weight is None else f'{promoted_weight:.2f}')}`。",
        "",
        "V93完整特征基线（非低维探针）审计：",
        pd.DataFrame([{
            "set": name,
            "initial_signals_per_day": stats["initial_signals_per_day"],
            "failed_campaigns": stats["failed_campaigns"],
            "recovery_accuracy": stats["recovery_accuracy"],
            "first_accuracy": stats["first_accuracy"],
        } for name, stats in v93_stats.items()]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "低维候选前沿详见 lowdim_frontier_v117.csv；逐信号审计对应 validation 选择的低维候选，即使它未被提升也不代表生产推荐。",
        "",
        f"通过冻结V93留出保护候选数：{len(guard)}；低维探针未达到替换条件时继续使用V93。",
    ]
    (RESULTS_DIR / "REPORT_V117.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v117.json").write_text(
        json.dumps(
            {
                "feature_count": len(CORE_FEATURES),
                "features": CORE_FEATURES,
                "policy": POLICY,
                "hist_weights": [0.0, 0.25, 0.5, 0.75, 1.0],
                "validation_start": str(val_start),
                "old_oos_start": str(old_start),
                "old_oos_end": str(old_end),
                "recent_start": str(recent_start),
                "recent_end": str(recent_end),
                "chosen_hist_weight": float(chosen["hist_weight"]),
                "promoted_hist_weight": promoted_weight,
                "v93_baseline_stats": v93_stats,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(json.dumps({"status": "PASS", "promoted_hist_weight": promoted_weight}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
