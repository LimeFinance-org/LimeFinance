#!/usr/bin/env python3
"""Small, causal on-chain augmentation probe for the strict 10m policy.

V113 keeps the V93 execution and threshold policy fixed and tests a tiny
predeclared residual overlay.  The overlay converts one verified on-chain
feature into a bounded probability adjustment:

    p_up_new = p_up_base - gain * tanh(feature / scale)

The negative sign is the only directional hypothesis tested here: recent
on-chain movement or a positive DEX-vs-Binance spread may mean-revert in the
next Binance contract bar.  Missing/stale observations contribute zero.  The
purpose is an honest robustness check, not a large feature search.

Selection uses the two validation halves and the existing >=40 initial
signals/day requirement.  The old OOS window and the newly downloaded recent
window are audits; a candidate is promoted only if it does not worsen either
audit or the held-out validation half.  Otherwise V93 remains the frozen
policy.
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
import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v113"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
MODEL_NAME = "blend_candidate"
GATE = "symbol_same_direction"
POLICY_NAME = "v92_eth_04_08_raise_btc_12_16_comp"
RECENT_PREDICTIONS = MODULE_DIR / "results_v94" / "predictions_recent_v94.csv"
FEATURES_PATH = MODULE_DIR / "data_onchain" / "10m" / "onchain_features_10m_v113.csv"

# This is deliberately small and declared before any validation result is
# read.  The feature scales are in natural units, not quantiles selected from
# the outcomes.  Gains are small enough that the on-chain stream is a residual
# signal rather than a replacement for the walk-forward model.
VARIANTS: tuple[dict, ...] = (
    {"name": "baseline_v93", "feature": None, "scale": 1.0, "gain": 0.0},
    {"name": "own_oc_ret1_rev_g010", "feature": "own_oc_ret1", "scale": 0.002, "gain": 0.010},
    {"name": "own_oc_ret1_rev_g020", "feature": "own_oc_ret1", "scale": 0.002, "gain": 0.020},
    {"name": "own_oc_ret1_rev_g030", "feature": "own_oc_ret1", "scale": 0.002, "gain": 0.030},
    {"name": "own_oc_ret3_rev_g010", "feature": "own_oc_ret3", "scale": 0.005, "gain": 0.010},
    {"name": "own_oc_ret3_rev_g020", "feature": "own_oc_ret3", "scale": 0.005, "gain": 0.020},
    {"name": "own_oc_ret3_rev_g030", "feature": "own_oc_ret3", "scale": 0.005, "gain": 0.030},
    {"name": "own_oc_ret6_rev_g010", "feature": "own_oc_ret6", "scale": 0.010, "gain": 0.010},
    {"name": "own_oc_ret6_rev_g020", "feature": "own_oc_ret6", "scale": 0.010, "gain": 0.020},
    {"name": "own_oc_ret6_rev_g030", "feature": "own_oc_ret6", "scale": 0.010, "gain": 0.030},
    {"name": "own_oc_spreadz_rev_g010", "feature": "own_oc_spread_z", "scale": 1.0, "gain": 0.010},
    {"name": "own_oc_spreadz_rev_g020", "feature": "own_oc_spread_z", "scale": 1.0, "gain": 0.020},
    {"name": "own_oc_spreadz_rev_g030", "feature": "own_oc_spread_z", "scale": 1.0, "gain": 0.030},
    {"name": "own_oc_spreadchg_rev_g010", "feature": "own_oc_spread_change1", "scale": 0.001, "gain": 0.010},
    {"name": "own_oc_spreadchg_rev_g020", "feature": "own_oc_spread_change1", "scale": 0.001, "gain": 0.020},
    {"name": "own_oc_spreadchg_rev_g030", "feature": "own_oc_spread_change1", "scale": 0.001, "gain": 0.030},
    {"name": "cross_oc_ret3_rev_g010", "feature": "cross_oc_ret3", "scale": 0.005, "gain": 0.010},
    {"name": "cross_oc_ret3_rev_g020", "feature": "cross_oc_ret3", "scale": 0.005, "gain": 0.020},
    {"name": "cross_oc_ret3_rev_g030", "feature": "cross_oc_ret3", "scale": 0.005, "gain": 0.030},
)


def _load_features() -> pd.DataFrame:
    if not FEATURES_PATH.exists():
        raise FileNotFoundError(FEATURES_PATH)
    frame = pd.read_csv(FEATURES_PATH, parse_dates=["event_time"])
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    return frame.sort_values("event_time").drop_duplicates("event_time").reset_index(drop=True)


def _load_segments() -> dict[str, pd.DataFrame]:
    validation, old_oos = v92._load_frames()
    validation_first, validation_second = v92._split_validation(validation)
    recent = pd.read_csv(RECENT_PREDICTIONS, parse_dates=["event_time"])
    recent["event_time"] = pd.to_datetime(recent["event_time"], utc=True)
    return {
        "validation_first": validation_first,
        "validation_second": validation_second,
        "validation_full": validation,
        "old_oos": old_oos,
        "recent": recent.sort_values(["event_time", "symbol"]).reset_index(drop=True),
    }


def _feature_series(frame: pd.DataFrame, feature: str | None) -> tuple[pd.Series, pd.Series]:
    """Return the row's own/cross feature and a conservative quality mask."""

    if feature is None:
        return pd.Series(0.0, index=frame.index), pd.Series(True, index=frame.index)
    if feature == "cross_oc_ret3":
        values = frame["oc_cross_ret_3"]
        quality = frame["btc_oc_valid_5"].eq(1) & frame["eth_oc_valid_5"].eq(1)
        return values, quality
    own = {
        "own_oc_ret1": "{asset}_oc_ret_1",
        "own_oc_ret3": "{asset}_oc_ret_3",
        "own_oc_ret6": "{asset}_oc_ret_6",
        "own_oc_spread_z": "{asset}_oc_spread_z_36",
        "own_oc_spread_change1": "{asset}_oc_spread_change_1",
    }[feature]
    btc_column = own.format(asset="btc")
    eth_column = own.format(asset="eth")
    values = pd.Series(
        np.where(frame["symbol"].eq("BTCUSDT"), frame[btc_column], frame[eth_column]),
        index=frame.index,
        dtype=float,
    )
    quality = pd.Series(
        np.where(
            frame["symbol"].eq("BTCUSDT"),
            frame["btc_oc_valid_5"].eq(1),
            frame["eth_oc_valid_5"].eq(1),
        ),
        index=frame.index,
        dtype=bool,
    )
    return values, quality


def _apply_variant(frame: pd.DataFrame, variant: dict) -> pd.DataFrame:
    """Add bounded causal probability/direction columns to a model frame."""

    work = frame.copy()
    base_p_up = work["p_up__blend_candidate"].astype(float)
    feature, quality = _feature_series(work, variant["feature"])
    bounded = np.tanh(feature.astype(float) / float(variant["scale"]))
    delta = -float(variant["gain"]) * bounded.where(quality & feature.notna(), 0.0)
    p_up = np.clip(base_p_up.to_numpy(float) + delta.to_numpy(float), 0.02, 0.98)
    work["p_up__blend_candidate"] = p_up
    work["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
    work["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
    work["onchain_overlay_feature"] = feature.to_numpy(float)
    work["onchain_overlay_active"] = (quality & feature.notna()).astype(int).to_numpy()
    return work


def _candidate_indices(
    context: v58.FastContext,
    score: np.ndarray,
    thresholds: dict[str, float],
    adjustments: tuple[dict, ...],
) -> np.ndarray:
    symbols = context.symbols
    gate_mask = context.gate_mask(MODEL_NAME, GATE)
    result = np.full(context.n_times, -1, dtype=np.int32)
    hour_blocks = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)
    for time_index in range(context.n_times):
        lo, hi = context.starts[time_index], context.ends[time_index]
        row_thresholds = np.asarray(
            [float(thresholds[str(symbol)]) for symbol in symbols[lo:hi]], dtype=float
        )
        for adjustment in adjustments:
            if int(adjustment["hour_block_utc"]) != int(hour_blocks[time_index]):
                continue
            row_thresholds[symbols[lo:hi] == str(adjustment["symbol"])] += float(
                adjustment["delta"]
            )
        eligible = np.flatnonzero(
            gate_mask[lo:hi]
            & np.isfinite(score[lo:hi])
            & (score[lo:hi] >= row_thresholds)
        )
        if len(eligible):
            result[time_index] = lo + int(eligible[np.argmax(score[lo:hi][eligible])])
    return result


def _days(frame: pd.DataFrame) -> int:
    if frame.empty:
        return 1
    return int((frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days + 1)


def _prepare(frame: pd.DataFrame, variant: dict, policy: dict) -> dict:
    work = _apply_variant(frame, variant)
    context = v58.FastContext(work)
    work = context.frame
    scores = work["p_correct__blend_candidate"].astype(float).to_numpy()
    p_up = work["p_up__blend_candidate"].astype(float).to_numpy()
    base_preds = work["predicted_label__blend_candidate"].astype(int).to_numpy()
    initial = _candidate_indices(
        context,
        scores,
        policy["initial_thresholds"],
        tuple(policy["adjustments"]),
    )
    retry = _candidate_indices(
        context,
        scores,
        {"BTCUSDT": v92.RETRY_THRESHOLDS["BTCUSDT"], "ETHUSDT": v92.RETRY_THRESHOLDS["ETHUSDT"]},
        (),
    )
    return {
        "frame": work,
        "context": context,
        "scores": scores,
        "base_preds": base_preds,
        "labels": work["label"].astype(int).to_numpy(),
        "p_up": p_up,
        "initial_candidates": initial,
        "retry_candidates": retry,
        "days": _days(work),
    }


def _simulate(frame: pd.DataFrame, variant: dict, policy: dict, with_routes: bool = False):
    prepared = _prepare(frame, variant, policy)
    return v70._simulate(prepared, ("current",) * (MAX_ATTEMPTS - 1), with_routes=with_routes)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _choose_validation(frontier: pd.DataFrame) -> pd.Series:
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


def _promotion_pass(chosen: pd.Series, baseline: pd.Series) -> bool:
    """Predeclared guard against selecting a validation-only improvement."""

    if str(chosen["variant"]) == str(baseline["variant"]):
        return True
    comparisons = (
        "validation_second_failed_campaigns",
        "old_oos_failed_campaigns",
        "recent_failed_campaigns",
    )
    if any(float(chosen[column]) > float(baseline[column]) for column in comparisons):
        return False
    return any(float(chosen[column]) < float(baseline[column]) for column in comparisons)


def _bucket_summary(audit: pd.DataFrame) -> pd.DataFrame:
    frame = audit.copy()
    if frame.empty:
        return pd.DataFrame()
    frame["score_bucket"] = pd.cut(
        frame["initial_p_correct"].astype(float),
        bins=(0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.65, 1.000001),
        labels=("50-52%", "52-54%", "54-56%", "56-58%", "58-60%", "60-65%", "65%+"),
        right=False,
        include_lowest=True,
    )
    return (
        frame.groupby("score_bucket", observed=False)
        .agg(
            signals=("first_correct", "size"),
            first_accuracy=("first_correct", "mean"),
            mean_p_correct=("initial_p_correct", "mean"),
            recovery_accuracy=("success", "mean"),
        )
        .reset_index()
    )


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    features = _load_features()
    segments = _load_segments()
    merged = {
        name: frame.merge(features, on="event_time", how="left", validate="many_to_one")
        for name, frame in segments.items()
    }
    policy = next(item for item in v92.POLICIES if item["name"] == POLICY_NAME)
    rows: list[dict] = []
    audit_cache: dict[tuple[str, str], pd.DataFrame] = {}
    for variant in VARIANTS:
        stats: dict[str, dict] = {}
        for segment_name, frame in merged.items():
            stats[segment_name], audit = _simulate(frame, variant, policy, with_routes=True)
            audit_cache[(variant["name"], segment_name)] = audit
        rows.append(
            {
                "variant": variant["name"],
                "feature": variant["feature"] or "none",
                "scale": float(variant["scale"]),
                "gain": float(variant["gain"]),
                **_prefix("validation_first", stats["validation_first"]),
                **_prefix("validation_second", stats["validation_second"]),
                **_prefix("validation_full", stats["validation_full"]),
                **_prefix("old_oos", stats["old_oos"]),
                **_prefix("recent", stats["recent"]),
            }
        )

    frontier = pd.DataFrame(rows)
    chosen_validation = _choose_validation(frontier)
    baseline = frontier[frontier["variant"].eq("baseline_v93")].iloc[0]
    promoted = chosen_validation if _promotion_pass(chosen_validation, baseline) else baseline
    promoted_variant = next(item for item in VARIANTS if item["name"] == str(promoted["variant"]))
    frontier["selected_on_validation"] = frontier["variant"].eq(chosen_validation["variant"]).astype(int)
    frontier["promoted_after_holdout_guard"] = frontier["variant"].eq(promoted["variant"]).astype(int)
    frontier = frontier.sort_values(
        ["promoted_after_holdout_guard", "selected_on_validation", "old_oos_failed_campaigns", "recent_failed_campaigns"],
        ascending=[False, False, True, True],
    )
    frontier.to_csv(RESULTS_DIR / "onchain_feature_frontier_v113.csv", index=False, encoding="utf-8-sig")

    for segment_name, filename in (
        ("old_oos", "signal_audit_old_oos_v113.csv"),
        ("recent", "signal_audit_recent_v113.csv"),
    ):
        audit = audit_cache[(str(promoted["variant"]), segment_name)].copy()
        audit.insert(0, "variant", str(promoted["variant"]))
        audit.to_csv(RESULTS_DIR / filename, index=False, encoding="utf-8-sig")
    _bucket_summary(audit_cache[(str(promoted["variant"]), "old_oos")]).to_csv(
        RESULTS_DIR / "signal_accuracy_buckets_old_oos_v113.csv", index=False, encoding="utf-8-sig"
    )
    _bucket_summary(audit_cache[(str(promoted["variant"]), "recent")]).to_csv(
        RESULTS_DIR / "signal_accuracy_buckets_recent_v113.csv", index=False, encoding="utf-8-sig"
    )

    promoted_row = frontier[frontier["variant"].eq(promoted["variant"])].iloc[0]
    report = [
        "# BTC/ETH 链上辅助特征探针 V113",
        "",
        "链上数据只使用已完成的 Ethereum 10m DEX 聚合K线；ETHUSDT为原生 Ether，BTCUSDT为已核验的 Ethereum WBTC代理。没有按ticker直接匹配。",
        "",
        "执行语义冻结为：10m、BTCUSDT/ETHUSDT全局单线程、等待上一笔结果、初始1笔+最多4次补仓（总计最多5笔）。",
        "",
        f"validation按两段共同筛选出的候选：`{chosen_validation['variant']}`。",
        f"经过预先声明的留出保护后实际保留：`{promoted['variant']}`。",
        "若候选只改善验证段、但使旧OOS或最新窗口变差，则回退到V93基线。",
        "",
        "## 保留策略统计",
        "",
        pd.DataFrame([promoted_row]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "## 解释",
        "",
        "`p_up_new = p_up_base - gain*tanh(onchain_feature/scale)`；缺失或质量不足时增量为0。volume/trade_count没有前向填充。",
        "",
        "完整前沿：`onchain_feature_frontier_v113.csv`；旧OOS和最新独立窗口逐战役审计分别在 `signal_audit_old_oos_v113.csv`、`signal_audit_recent_v113.csv`。",
        "",
        "单个信号准确率按 `initial_p_correct` 分桶保存；这是历史条件统计，不是未来保证。",
    ]
    (RESULTS_DIR / "REPORT_V113.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    metadata = {
        "policy_name": POLICY_NAME,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "target_initial_signals_per_day": TARGET_INITIAL_PER_DAY,
        "selection": "validation first/second halves; worst failures then sum failures, accuracy, capacity",
        "holdout_guard": "validation second, old OOS, and recent failed campaigns must not worsen baseline; at least one strict improvement",
        "validation_selected_variant": str(chosen_validation["variant"]),
        "promoted_variant": str(promoted["variant"]),
        "variants": list(VARIANTS),
        "feature_manifest": str(onchain.FEATURE_MANIFEST),
    }
    (RESULTS_DIR / "run_metadata_v113.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "validation_selected_variant": str(chosen_validation["variant"]),
                "promoted_variant": str(promoted["variant"]),
                "baseline_old_oos_failures": int(baseline["old_oos_failed_campaigns"]),
                "promoted_old_oos_failures": int(promoted["old_oos_failed_campaigns"]),
                "baseline_recent_failures": int(baseline["recent_failed_campaigns"]),
                "promoted_recent_failures": int(promoted["recent_failed_campaigns"]),
                "promoted_old_oos_initial_per_day": float(promoted["old_oos_initial_signals_per_day"]),
                "promoted_recent_initial_per_day": float(promoted["recent_initial_signals_per_day"]),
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
