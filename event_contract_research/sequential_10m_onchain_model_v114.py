#!/usr/bin/env python3
"""Causal walk-forward model test with a small verified on-chain feature set.

V114 is the second, stricter on-chain experiment.  It keeps the V93 policy,
threshold schedule, one-order state machine and five-total-attempt limit
fixed.  Only the model input changes: a predeclared set of row-wise BTC/ETH
on-chain features is appended to the existing V21 feature set, and the same
14-day rolling HistGB/LGBM fitting is replayed from the historical data.

The feature set is intentionally compact and excludes WBTC trade_count,
which is unavailable for most minutes.  Quality flags stay explicit and
volume/trade values are never forward-filled.  The model is compared on
validation halves, frozen old OOS, and a fresh recent extension; a candidate
is promoted only when a predeclared holdout guard passes.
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

import onchain_features_v113 as onchain  # noqa: E402
import sequential_10m_model_blend_v77 as v77  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_rolling_optimizer_v62 as v62  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v114"
FEATURES_PATH = MODULE_DIR / "data_onchain" / "10m" / "onchain_features_10m_v113.csv"
RECENT_MANIFEST = MODULE_DIR / "data_recent" / "manifest_recent.json"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
POLICY_NAME = "v92_eth_04_08_raise_btc_12_16_comp"
ROLLING_WINDOW_DAYS = 14
MODEL_KINDS = ("hist", "lgbm")
BLEND_WEIGHTS = (0.0, 0.25, 0.50, 0.75, 1.0)

# Predeclared row-wise fields.  The table is wide (BTC and ETH columns), but
# the model sees the candidate asset's own value plus the other asset's value
# and a signed own-minus-other relative value.  This avoids accidentally
# teaching the model that the BTCUSDT row always means the BTC columns.
ONCHAIN_ROW_FEATURES = (
    "own_oc_ret_1",
    "own_oc_ret_3",
    "own_oc_ret_6",
    "own_oc_range_1",
    "own_oc_volume_z_36",
    "own_oc_spread_z_36",
    "own_oc_spread_change_1",
    "own_oc_coverage",
    "own_oc_valid_5",
    "other_oc_ret_3",
    "other_oc_valid_5",
    "own_minus_other_oc_ret_3",
    "own_minus_other_oc_spread_change_1",
)


def _load_onchain_table() -> pd.DataFrame:
    frame = pd.read_csv(FEATURES_PATH, parse_dates=["event_time"])
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    return frame.sort_values("event_time").drop_duplicates("event_time").reset_index(drop=True)


def _load_historical_events() -> tuple[pd.DataFrame, list[str]]:
    events, base_features = v35.build_dataset()
    event_frame = events[events["horizon_minutes"].eq(10)].copy()
    return event_frame.sort_values(["event_time", "symbol"]).reset_index(drop=True), list(base_features)


def _load_base_segments() -> dict[str, pd.DataFrame]:
    validation, old_oos = v92._load_frames()
    validation_first, validation_second = v92._split_validation(validation)
    recent = pd.read_csv(
        MODULE_DIR / "results_v94" / "predictions_recent_v94.csv", parse_dates=["event_time"]
    )
    recent["event_time"] = pd.to_datetime(recent["event_time"], utc=True)
    return {
        "validation_first": validation_first,
        "validation_second": validation_second,
        "validation_full": validation,
        "old_oos": old_oos,
        "recent": recent.sort_values(["event_time", "symbol"]).reset_index(drop=True),
    }


def _add_row_features(events: pd.DataFrame, table: pd.DataFrame) -> pd.DataFrame:
    """Merge the as-of-completed 10m table and derive row-wise features."""

    work = events.merge(table, on="event_time", how="left", validate="many_to_one")
    is_btc = work["symbol"].eq("BTCUSDT")
    own = {
        "own_oc_ret_1": ("btc_oc_ret_1", "eth_oc_ret_1"),
        "own_oc_ret_3": ("btc_oc_ret_3", "eth_oc_ret_3"),
        "own_oc_ret_6": ("btc_oc_ret_6", "eth_oc_ret_6"),
        "own_oc_range_1": ("btc_oc_range_1", "eth_oc_range_1"),
        "own_oc_volume_z_36": ("btc_oc_volume_z_36", "eth_oc_volume_z_36"),
        "own_oc_spread_z_36": ("btc_oc_spread_z_36", "eth_oc_spread_z_36"),
        "own_oc_spread_change_1": ("btc_oc_spread_change_1", "eth_oc_spread_change_1"),
        "own_oc_coverage": ("btc_coverage", "eth_coverage"),
        "own_oc_valid_5": ("btc_oc_valid_5", "eth_oc_valid_5"),
        "other_oc_ret_3": ("eth_oc_ret_3", "btc_oc_ret_3"),
        "other_oc_valid_5": ("eth_oc_valid_5", "btc_oc_valid_5"),
    }
    for name, (btc_col, eth_col) in own.items():
        work[name] = np.where(is_btc, work[btc_col], work[eth_col])
    work["own_minus_other_oc_ret_3"] = np.where(
        is_btc,
        work["oc_cross_ret_3"],
        -work["oc_cross_ret_3"],
    )
    work["own_minus_other_oc_spread_change_1"] = np.where(
        is_btc,
        work["btc_oc_spread_change_1"] - work["eth_oc_spread_change_1"],
        work["eth_oc_spread_change_1"] - work["btc_oc_spread_change_1"],
    )
    # Keep extreme stale-price artifacts from dominating a tree split.  The
    # raw values remain in the provenance feature table for audit.
    for column in (
        "own_oc_ret_1",
        "own_oc_ret_3",
        "own_oc_ret_6",
        "other_oc_ret_3",
        "own_minus_other_oc_ret_3",
    ):
        work[column] = work[column].clip(-0.10, 0.10)
    for column in ("own_oc_spread_z_36",):
        work[column] = work[column].clip(-8.0, 8.0)
    return work


def _build_model_predictions(
    events: pd.DataFrame,
    features: list[str],
    start: pd.Timestamp,
    end: pd.Timestamp,
    output_tag: str,
) -> dict[str, pd.DataFrame]:
    outputs: dict[str, pd.DataFrame] = {}
    for kind in MODEL_KINDS:
        print(json.dumps({"status": "onchain_model_fit", "kind": kind}), flush=True)
        output = v62._dynamic_predictions(
            events,
            features,
            start,
            end,
            kind,
            ROLLING_WINDOW_DAYS,
        )
        outputs[kind] = output
        output.to_csv(
            RESULTS_DIR / f"predictions_{output_tag}_{kind}_onchain_v114.csv",
            index=False,
            encoding="utf-8-sig",
        )
    return outputs


def _blend_predictions(models: dict[str, pd.DataFrame], hist_weight: float) -> pd.DataFrame:
    left = models["hist"].rename(columns={"p_up": "p_up_hist"})
    right = models["lgbm"][["event_time", "symbol", "p_up"]].rename(columns={"p_up": "p_up_lgbm"})
    output = left.merge(right, on=["event_time", "symbol"], how="inner", validate="one_to_one")
    p_up = float(hist_weight) * output["p_up_hist"].astype(float) + (1.0 - float(hist_weight)) * output["p_up_lgbm"].astype(float)
    result = output[["event_time", "symbol", "label", "future_return", "cross_return_diff_48"]].copy()
    result["p_up__blend_candidate"] = p_up.to_numpy()
    result["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up).to_numpy()
    result["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int).to_numpy()
    return result.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _stats_by_segment(frame: pd.DataFrame, policy: dict) -> dict[str, dict]:
    validation_first, validation_second = v92._split_validation(frame)
    outputs: dict[str, dict] = {}
    for name, part in (
        ("validation_first", validation_first),
        ("validation_second", validation_second),
        ("validation_full", frame),
    ):
        outputs[name] = v92._simulate(part, policy)[0]
    return outputs


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _select(frontier: pd.DataFrame) -> pd.Series:
    eligible = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    pool["validation_worst_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].max(axis=1)
    pool["validation_sum_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].sum(axis=1)
    return pool.sort_values(
        [
            "validation_worst_failures",
            "validation_sum_failures",
            "validation_full_first_accuracy",
            "validation_full_initial_signals_per_day",
        ],
        ascending=[True, True, False, False],
    ).iloc[0]


def _holdout_guard(chosen: pd.Series, baseline: pd.Series) -> bool:
    if str(chosen["candidate"]) == "baseline_v93":
        return True
    for column in ("validation_second_failed_campaigns", "old_oos_failed_campaigns", "recent_failed_campaigns"):
        if float(chosen[column]) > float(baseline[column]):
            return False
    return any(
        float(chosen[column]) < float(baseline[column])
        for column in ("validation_second_failed_campaigns", "old_oos_failed_campaigns", "recent_failed_campaigns")
    )


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    feature_table = _load_onchain_table()
    historical, base_features = _load_historical_events()
    historical = _add_row_features(historical, feature_table)
    model_features = list(dict.fromkeys(base_features + list(ONCHAIN_ROW_FEATURES)))
    base_segments = _load_base_segments()
    baseline_policy = next(item for item in v92.POLICIES if item["name"] == POLICY_NAME)

    # Use the frozen V77 split boundaries, so the new model is compared on the
    # same samples as the already-audited V93 baseline.
    old_validation = base_segments["validation_full"]
    old_oos = base_segments["old_oos"]
    val_start = old_validation["event_time"].min()
    val_end = old_oos["event_time"].min()
    oos_end = old_oos["event_time"].max() + pd.Timedelta(minutes=10)
    historical_models = _build_model_predictions(
        historical, model_features, val_start, oos_end, "historical"
    )

    # Build a recent causal extension using historical events as the training
    # reservoir.  The recent events are independently downloaded and are not
    # used to select the feature set or policy.
    # v94's builder intentionally returns the complete old+recent raw history.
    # Keep that full table as the training reservoir, but evaluate only from
    # the independently downloaded extension start onward.
    recent_metadata = json.loads(RECENT_MANIFEST.read_text(encoding="utf-8"))
    recent_window_start = pd.Timestamp(recent_metadata["start_time_utc"])
    combined = _add_row_features(v94._build_events(), feature_table)
    recent_eval = combined[combined["event_time"].ge(recent_window_start)].copy()
    if recent_eval.empty:
        raise RuntimeError("recent extension contains no event rows")
    recent_start = recent_eval["event_time"].min()
    recent_end = recent_eval["event_time"].max() + pd.Timedelta(minutes=10)
    recent_models = _build_model_predictions(
        combined, model_features, recent_start, recent_end, "recent"
    )

    base_old = base_segments["old_oos"]
    base_recent = base_segments["recent"]
    rows: list[dict] = []
    model_cache: dict[tuple[str, float], tuple[pd.DataFrame, pd.DataFrame]] = {}
    for hist_weight in BLEND_WEIGHTS:
        old_frame = _blend_predictions(historical_models, hist_weight)
        recent_frame = _blend_predictions(recent_models, hist_weight)
        model_cache[("onchain", float(hist_weight))] = (old_frame, recent_frame)
        val_stats = _stats_by_segment(old_frame[old_frame["event_time"].lt(val_end)], baseline_policy)
        old_stats = v92._simulate(old_frame[old_frame["event_time"].ge(val_end)], baseline_policy)[0]
        recent_stats = v92._simulate(recent_frame, baseline_policy)[0]
        rows.append(
            {
                "candidate": f"onchain_hist_weight_{hist_weight:.2f}",
                "model_type": "base_plus_onchain_features",
                "hist_weight": float(hist_weight),
                **_prefix("validation_first", val_stats["validation_first"]),
                **_prefix("validation_second", val_stats["validation_second"]),
                **_prefix("validation_full", val_stats["validation_full"]),
                **_prefix("old_oos", old_stats),
                **_prefix("recent", recent_stats),
            }
        )

    # The cached V93 baseline is a fixed comparator, not a newly searched row.
    baseline_row = {
        "candidate": "baseline_v93",
        "model_type": "frozen_cached_v77_blend",
        "hist_weight": np.nan,
    }
    for name, part in (
        ("validation_first", base_segments["validation_first"]),
        ("validation_second", base_segments["validation_second"]),
        ("validation_full", base_segments["validation_full"]),
        ("old_oos", base_old),
        ("recent", base_recent),
    ):
        baseline_row.update(_prefix(name, v92._simulate(part, baseline_policy)[0]))
    frontier = pd.DataFrame([baseline_row, *rows])
    chosen = _select(frontier)
    baseline = frontier[frontier["candidate"].eq("baseline_v93")].iloc[0]
    promoted = chosen if _holdout_guard(chosen, baseline) else baseline
    frontier["selected_on_validation"] = frontier["candidate"].eq(chosen["candidate"]).astype(int)
    frontier["promoted_after_holdout_guard"] = frontier["candidate"].eq(promoted["candidate"]).astype(int)
    frontier = frontier.sort_values(
        ["promoted_after_holdout_guard", "selected_on_validation", "old_oos_failed_campaigns", "recent_failed_campaigns"],
        ascending=[False, False, True, True],
    )
    frontier.to_csv(RESULTS_DIR / "onchain_model_frontier_v114.csv", index=False, encoding="utf-8-sig")

    promoted_frame_old = base_old
    promoted_frame_recent = base_recent
    if str(promoted["candidate"]) != "baseline_v93":
        promoted_frame_old, promoted_frame_recent = model_cache[("onchain", float(promoted["hist_weight"]))]
    for name, frame, filename in (
        ("old_oos", promoted_frame_old, "signal_audit_old_oos_v114.csv"),
        ("recent", promoted_frame_recent, "signal_audit_recent_v114.csv"),
    ):
        audit = v92._simulate(frame, baseline_policy, with_routes=True)[1]
        audit.insert(0, "candidate", str(promoted["candidate"]))
        audit.to_csv(RESULTS_DIR / filename, index=False, encoding="utf-8-sig")

    report = [
        "# BTC/ETH 链上特征滚动模型检验 V114",
        "",
        "V114将已核验的ETH原生币/WBTC代理链上10m特征加入原V21特征集，按原14天滚动HistGB/LGBM因果重训；只加入少量自有/他方收益、价差、成交量z分数和覆盖率字段。",
        "",
        "V93的门槛、同向门控、补仓方向、10m单线程和最多5笔总尝试全部冻结；没有在OOS或最新窗口重新调参。",
        "",
        f"validation两段共同筛选：`{chosen['candidate']}`。",
        f"经过验证后段、旧OOS和最新独立窗口的预先声明保护后保留：`{promoted['candidate']}`。",
        "",
        pd.DataFrame([promoted]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿：`onchain_model_frontier_v114.csv`；逐战役审计：`signal_audit_old_oos_v114.csv`、`signal_audit_recent_v114.csv`。",
        "",
        "若最终保留baseline，含义是链上数据在当前样本和稳健保护下没有提供足够的增量证据，不把偶然验证改善当成可交易优化。",
    ]
    (RESULTS_DIR / "REPORT_V114.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    metadata = {
        "policy_name": POLICY_NAME,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "rolling_window_days": ROLLING_WINDOW_DAYS,
        "base_feature_count": len(base_features),
        "onchain_row_features": list(ONCHAIN_ROW_FEATURES),
        "model_kinds": list(MODEL_KINDS),
        "blend_weights": list(BLEND_WEIGHTS),
        "validation_selected_candidate": str(chosen["candidate"]),
        "promoted_candidate": str(promoted["candidate"]),
        "selection": "validation first/second halves; worst failures then sum failures, accuracy, capacity",
        "holdout_guard": "validation second, old OOS, recent failed campaigns must not worsen baseline; at least one strict improvement",
        "feature_manifest": str(onchain.FEATURE_MANIFEST),
    }
    (RESULTS_DIR / "run_metadata_v114.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "validation_selected_candidate": str(chosen["candidate"]),
                "promoted_candidate": str(promoted["candidate"]),
                "baseline_old_oos_failures": int(baseline["old_oos_failed_campaigns"]),
                "promoted_old_oos_failures": int(promoted["old_oos_failed_campaigns"]),
                "baseline_recent_failures": int(baseline["recent_failed_campaigns"]),
                "promoted_recent_failures": int(promoted["recent_failed_campaigns"]),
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
