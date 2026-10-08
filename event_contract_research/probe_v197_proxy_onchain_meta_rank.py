#!/usr/bin/env python3
"""V197: address-audited WETH/WBTC proxy features as meta-correctness rank.

The native-asset audit says the event symbols are native BTC and native ETH.
The local Binance Web3 candle files are *not* those native assets: they are
Ethereum WBTC and WETH proxy diagnostics with explicit contracts.  V197
therefore never labels them as native BTC/ETH.  It tests only whether these
proxy observations add information when ranking an already-qualified frozen
V189 initial signal.

If a proxy observation is unavailable at a target timestamp, the row uses
the original V189 rank exactly.  No proxy feature changes the direction,
threshold, fallback, retry route, or five-attempt controller.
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

import probe_v173_asset_diversity_retry as v173  # noqa: E402
import probe_v196_meta_correct_rank as v196  # noqa: E402
import probe_v189_asset_switch_margin as v189  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v197"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
SELECTION_SEGMENT = "validation_first_late"
HOLDOUTS = ("validation_second", "old_oos", "recent")

BASE_FEATURES = (
    "p_correct__blend_candidate",
    "p_up__blend_candidate",
    "predicted_label__blend_candidate",
)

# These columns are from the exact-addressed V142 proxy feature file.  They
# are deliberately broad, low-dimensional quality/return/spread descriptors;
# no outcome-selected feature is added after inspecting a holdout.
PROXY_FEATURES = (
    "btc_oc_ret_1",
    "btc_oc_ret_3",
    "btc_oc_ret_6",
    "btc_oc_volume_z_36",
    "btc_oc_spread_z_36",
    "btc_oc_valid_5",
    "btc_coverage",
    "btc_last_observation_age_min",
    "eth_oc_ret_1",
    "eth_oc_ret_3",
    "eth_oc_ret_6",
    "eth_oc_volume_z_36",
    "eth_oc_spread_z_36",
    "eth_oc_valid_5",
    "eth_coverage",
    "eth_last_observation_age_min",
    "oc_cross_ret_3",
    "oc_cross_spread_change_1",
    "onchain_available",
    "symbol_is_eth",
)
META_FEATURES = (*BASE_FEATURES, *PROXY_FEATURES)
MODEL_KINDS = ("logit", "hist_low")
ALPHAS = (0.00, 0.10, 0.20, 0.30, 0.50, 0.70, 1.00)


def _load_frames() -> dict[str, pd.DataFrame]:
    segments = v173._load_segments()
    early, late = v92._split_validation(segments["validation_first"])
    return {
        "validation_first_early": early,
        "validation_first_late": late,
        "validation_second": segments["validation_second"],
        "old_oos": segments["old_oos"],
        "recent": segments["recent"],
    }


def _attach_proxy(frame: pd.DataFrame, proxy: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    output["symbol_is_eth"] = output["symbol"].eq("ETHUSDT").astype(float)
    merged = output.merge(
        proxy[["event_time", *PROXY_FEATURES[:-2]]],
        on="event_time",
        how="left",
        validate="many_to_one",
    )
    quality_columns = [name for name in PROXY_FEATURES[:-2] if name != "onchain_available"]
    merged["onchain_available"] = merged[quality_columns].notna().any(axis=1).astype(float)
    # No forward-fill: a missing proxy observation is a causal availability
    # state and the simulator will fall back to the base rank for that row.
    missing = int(merged["onchain_available"].eq(0).sum())
    merged.attrs["proxy_missing_rows"] = missing
    return merged


def _fit_predict_proxy(train_frames: list[pd.DataFrame], evaluation: pd.DataFrame, kind: str) -> pd.DataFrame:
    """Use V196's causal correctness target/model with this fixed feature set."""
    old_features = v196.META_FEATURES
    v196.META_FEATURES = META_FEATURES
    try:
        return v196._fit_predict(train_frames, evaluation, kind)
    finally:
        v196.META_FEATURES = old_features


def _simulate(frame: pd.DataFrame, alpha: float) -> dict:
    old_features = v196.META_FEATURES
    v196.META_FEATURES = META_FEATURES
    try:
        return v196._simulate(frame, alpha)
    finally:
        v196.META_FEATURES = old_features


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _load_frames()
    proxy_path = MODULE_DIR / "data_onchain_v142" / "10m" / "onchain_features_10m_v113.csv"
    proxy = pd.read_csv(proxy_path, parse_dates=["event_time"])
    proxy["event_time"] = pd.to_datetime(proxy["event_time"], utc=True)
    proxy = proxy.sort_values("event_time").drop_duplicates("event_time").reset_index(drop=True)
    missing_proxy_columns = [name for name in PROXY_FEATURES[:-2] if name not in proxy.columns]
    if missing_proxy_columns:
        raise RuntimeError(f"proxy feature columns missing: {missing_proxy_columns}")

    attached = {name: _attach_proxy(frame, proxy) for name, frame in frames.items()}
    for frame in attached.values():
        frame["meta_target_correct"] = (
            frame["predicted_label__blend_candidate"].astype(int)
            == frame["label"].astype(int)
        ).astype(int)

    train_before = {
        "validation_first_late": [attached["validation_first_early"]],
        "validation_second": [attached["validation_first_early"], attached["validation_first_late"]],
        "old_oos": [
            attached["validation_first_early"],
            attached["validation_first_late"],
            attached["validation_second"],
        ],
        "recent": [
            attached["validation_first_early"],
            attached["validation_first_late"],
            attached["validation_second"],
            attached["old_oos"],
        ],
    }

    scored: dict[str, dict[str, pd.DataFrame]] = {}
    availability: dict[str, int] = {}
    for target, train_frames in train_before.items():
        scored[target] = {}
        availability[target] = int(attached[target]["onchain_available"].sum())
        for kind in MODEL_KINDS:
            result = _fit_predict_proxy(train_frames, attached[target], kind)
            # An unavailable proxy row must be exactly the V189 base rank.
            result.loc[result["onchain_available"].eq(0), "meta_p_correct"] = result.loc[
                result["onchain_available"].eq(0), "p_correct__blend_candidate"
            ]
            scored[target][kind] = result
            print(
                json.dumps(
                    {
                        "status": "proxy_meta_fit",
                        "target": target,
                        "kind": kind,
                        "train_rows": int(sum(len(item) for item in train_frames)),
                        "evaluation_rows": int(len(result)),
                        "available_rows": int(result["onchain_available"].sum()),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )

    inner_rows: list[dict] = []
    for kind in MODEL_KINDS:
        for alpha in ALPHAS:
            stats = _simulate(scored[SELECTION_SEGMENT][kind], alpha)
            inner_rows.append(
                {
                    "candidate": f"{kind}_proxy_meta_a{alpha:.2f}",
                    "kind": kind,
                    "alpha": float(alpha),
                    **_prefix("stats", stats),
                }
            )
    inner = pd.DataFrame(inner_rows)
    eligible = inner[inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else inner.copy()
    selected = pool.sort_values(
        [
            "stats_failed_campaigns",
            "stats_incomplete_campaigns",
            "stats_first_accuracy",
            "stats_initial_signals_per_day",
            "alpha",
        ],
        ascending=[True, True, False, False, True],
    ).iloc[0]
    selected_name = str(selected["candidate"])
    selected_kind = str(selected["kind"])
    selected_alpha = float(selected["alpha"])

    outer_rows: list[dict] = []
    for holdout in HOLDOUTS:
        candidate = _simulate(scored[holdout][selected_kind], selected_alpha)
        baseline = _simulate(frames[holdout], 0.0)
        outer_rows.append(
            {
                "candidate": selected_name,
                "holdout": holdout,
                **_prefix("candidate", candidate),
                **_prefix("baseline_v189", baseline),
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
    inner["promoted"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)

    inner.to_csv(RESULTS_DIR / "nested_selection_frontier_v197.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v197.csv", index=False, encoding="utf-8-sig")
    metadata = {
        "proxy_identity": {
            "BTCUSDT": "Ethereum WBTC proxy 0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599",
            "ETHUSDT": "Ethereum WETH proxy 0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
            "native_assets_not_substituted": True,
        },
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "base_route": "V189 any_after2 margin 0.06",
        "selection_segment": SELECTION_SEGMENT,
        "training_is_strictly_prior": True,
        "proxy_feature_count": len(PROXY_FEATURES),
        "proxy_available_rows_by_target": availability,
        "selected_candidate": selected_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if guard else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v197.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    report = [
        "# 严格10m WETH/WBTC代理链上正确性排序探针 V197",
        "",
        "V197严格区分原生资产与代理：原生BTC/ETH不被替换；本地文件只标记为Ethereum WBTC/WETH代理。代理数据只作为冻结V189首单的正确性排序输入，缺失时逐行回退V189。",
        f"留出选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{selected_name if guard else 'baseline_v189'}`。",
        f"五笔全错外层硬门槛：`{'PASS' if zero_five_loss else 'FAIL'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "代理特征前沿见 `nested_selection_frontier_v197.csv`；外层比较见 `nested_outer_comparison_v197.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V197.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "outer_guard": guard,
                "zero_five_loss_on_outer": zero_five_loss,
                "promoted": selected_name if guard else "baseline_v189",
                "proxy_available_rows_by_target": availability,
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
