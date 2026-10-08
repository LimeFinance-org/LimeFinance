#!/usr/bin/env python3
"""V153: nested route-risk ranking with a small causal raw-feature set.

V144 used only score/cross-section and lagged hit-state features for its
expanded candidate pool.  V153 adds a predeclared, domain-sized set of
already-completed-bar, 1m-path, flow, volatility and cross-asset features to
the route-risk model.  It does not change the direction model or retry route.

The risk label is the exact forward outcome of the current-direction five
attempt route.  The model is trained only on completed candidates before each
evaluation segment.  Pool/model/cutoff selection is made inside the first
validation half; validation's second half, old OOS and recent data remain
outer audits.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_route_selective_v144 as v144  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_retry_state_model_v100 as v100  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v153"
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0
MODEL_KINDS = ("logistic", "hist")
RISK_CUTOFFS = (0.15, 0.25, 0.40, 0.60, 1.00)

# The risk model sees current causal model confidence/state plus a fixed set
# of market descriptors.  No feature is selected after looking at V153.
RAW_FEATURES = (
    "ret_1",
    "ret_3",
    "ret_6",
    "ret_12",
    "ret_24",
    "ret_48",
    "buy_ratio_quote",
    "buy_imbalance_6",
    "buy_imbalance_24",
    "buy_ratio_change_3",
    "buy_ratio_change_6",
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
)
STATE_FEATURES = tuple(v144.RISK_FEATURES)
RISK_FEATURES = tuple(dict.fromkeys([*STATE_FEATURES, *RAW_FEATURES]))

# Reuse V144's exact route label, pool construction and simulation, but make
# its feature lookup point to this frozen feature list.
v144.RISK_FEATURES = RISK_FEATURES


def _enrich_segments(segments: dict[str, pd.DataFrame]) -> tuple[dict[str, pd.DataFrame], dict]:
    events = v94._build_events()
    missing = [column for column in RAW_FEATURES if column not in events.columns]
    if missing:
        raise RuntimeError(f"missing raw risk features: {missing}")
    raw = events[["event_time", "symbol", *RAW_FEATURES]].copy()
    raw["event_time"] = pd.to_datetime(raw["event_time"], utc=True)
    output: dict[str, pd.DataFrame] = {}
    for name, frame in segments.items():
        enriched = frame.copy()
        enriched["event_time"] = pd.to_datetime(enriched["event_time"], utc=True)
        enriched = enriched.merge(
            raw,
            on=["event_time", "symbol"],
            how="left",
            validate="one_to_one",
        )
        output[name] = enriched.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    return output, {
        "raw_event_rows": int(len(raw)),
        "raw_feature_count": len(RAW_FEATURES),
        "risk_feature_count": len(RISK_FEATURES),
        "raw_start": raw["event_time"].min().isoformat(),
        "raw_end": raw["event_time"].max().isoformat(),
    }


def _public(stats: dict) -> dict:
    return {key: value for key, value in stats.items() if key != "audit"}


def _prefixed(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in _public(stats).items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = v144._load_segments()
    segments, raw_meta = _enrich_segments(segments)
    # _state_segments preserves the input columns while adding lagged state
    # columns, so the raw feature columns remain available to the risk model.
    states = v144._state_segments(segments)

    inner_rows: list[dict] = []
    inner_audits: dict[tuple[str, str, float], pd.DataFrame] = {}
    for pool in v144.POOL_SPECS:
        for kind in MODEL_KINDS:
            for cutoff in RISK_CUTOFFS:
                stats, audit, meta = v144._fit_and_score(
                    states["inner_first"],
                    states["inner_second"],
                    pool,
                    kind,
                    cutoff,
                )
                inner_rows.append(
                    {
                        "pool": pool["name"],
                        "model": kind,
                        "risk_cutoff": cutoff,
                        **_prefixed("inner", stats),
                        "inner_train_candidate_rows": meta["train_candidate_rows"],
                        "inner_eval_candidate_rows": meta["eval_candidate_rows"],
                        "inner_train_failures": meta["train_candidate_failures"],
                    }
                )
                inner_audits[(pool["name"], kind, cutoff)] = audit
    inner = pd.DataFrame(inner_rows)
    eligible = inner[inner["inner_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else inner.copy()
    selected = pool.sort_values(
        [
            "inner_failed_campaigns",
            "inner_incomplete_campaigns",
            "inner_first_accuracy",
            "inner_initial_signals_per_day",
            "pool",
            "model",
            "risk_cutoff",
        ],
        ascending=[True, True, False, False, True, True, True],
    ).iloc[0]
    selected_key = (
        str(selected["pool"]),
        str(selected["model"]),
        float(selected["risk_cutoff"]),
    )
    pool_by_name = {item["name"]: item for item in v144.POOL_SPECS}
    selected_pool = pool_by_name[selected_key[0]]

    train_frames = {
        "validation_second": states["validation_first"],
        "old": states["validation"],
        "recent": pd.concat(
            [states["validation"], states["old"]], ignore_index=True
        ).sort_values(["event_time", "symbol"]).reset_index(drop=True),
    }
    eval_frames = {
        "validation_second": states["validation_second"],
        "old": states["old"],
        "recent": states["recent"],
    }
    outer: dict[str, dict] = {}
    audits: dict[str, pd.DataFrame] = {}
    metas: dict[str, dict] = {}
    for name in train_frames:
        stats, audit, meta = v144._fit_and_score(
            train_frames[name],
            eval_frames[name],
            selected_pool,
            selected_key[1],
            selected_key[2],
        )
        outer[name] = stats
        audits[name] = audit
        metas[name] = meta

    baseline: dict[str, dict] = {}
    for name, frame in eval_frames.items():
        baseline[name], _ = v144._baseline(frame)

    capacity_ok = all(
        outer[name]["initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY for name in outer
    )
    no_worse = all(
        outer[name][key] <= baseline[name][key]
        for name in outer
        for key in ("failed_campaigns", "incomplete_campaigns")
    )
    strict = any(
        outer[name][key] < baseline[name][key]
        for name in outer
        for key in ("failed_campaigns", "incomplete_campaigns")
    )
    guard = bool(capacity_ok and no_worse and strict)
    promoted = "raw_route_risk_v153" if guard else "baseline_v93"

    inner["selected_on_inner"] = (
        inner["pool"].eq(selected_key[0])
        & inner["model"].eq(selected_key[1])
        & inner["risk_cutoff"].eq(selected_key[2])
    ).astype(int)
    inner.to_csv(RESULTS_DIR / "raw_route_risk_inner_frontier_v153.csv", index=False, encoding="utf-8-sig")
    rows = []
    for configuration, values in (("raw_route_risk_v153", outer), ("baseline_v93", baseline)):
        row = {"configuration": configuration, "selected_on_inner": int(configuration == "raw_route_risk_v153")}
        for name, stats in values.items():
            row.update(_prefixed(name, stats))
        rows.append(row)
    frontier = pd.DataFrame(rows)
    frontier["promoted"] = frontier["configuration"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "raw_route_risk_frontier_v153.csv", index=False, encoding="utf-8-sig")
    for name, audit in audits.items():
        audit.insert(0, "configuration", "raw_route_risk_v153")
        audit.to_csv(RESULTS_DIR / f"signal_audit_{name}_v153.csv", index=False, encoding="utf-8-sig")

    report = [
        "# V153 小型原始特征路线风险筛选",
        "",
        "V93方向模型、补仓方向和5笔状态机冻结；扩展候选池后，使用过去完成路线的失败标签训练低维风险模型。原始特征只来自事件时刻以前的已完成K线/1m路径/成交结构/横截面状态。",
        "",
        f"内层选择：`{selected_key[0]} / {selected_key[1]} / cutoff={selected_key[2]:.2f}`；内层容量可行组合：{len(eligible)}。",
        f"外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`；容量={capacity_ok}，失败/未完成不变差={no_worse}，严格改善={strict}。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        "内层前沿：`raw_route_risk_inner_frontier_v153.csv`；外层逐战役：`signal_audit_*_v153.csv`。",
        "",
        "路线风险是统计筛选，不是未来五笔内100%的保证；外层保护未通过时不升级。",
    ]
    (RESULTS_DIR / "REPORT_V153.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v153.json").write_text(
        json.dumps(
            {
                "max_total_attempts": MAX_ATTEMPTS,
                "target_initial_signals_per_day": TARGET_INITIAL_PER_DAY,
                "risk_features": list(RISK_FEATURES),
                "raw_features": list(RAW_FEATURES),
                "pool_specs": list(v144.POOL_SPECS),
                "model_kinds": MODEL_KINDS,
                "risk_cutoffs": RISK_CUTOFFS,
                "nested_selection": "inner second half of validation first half",
                "selected": {
                    "pool": selected_key[0],
                    "model": selected_key[1],
                    "risk_cutoff": selected_key[2],
                },
                "inner_eligible_count": int(len(eligible)),
                "raw_meta": raw_meta,
                "outer_meta": metas,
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
                "selected": {
                    "pool": selected_key[0],
                    "model": selected_key[1],
                    "risk_cutoff": selected_key[2],
                },
                "inner_eligible_count": int(len(eligible)),
                "outer": {name: _public(stats) for name, stats in outer.items()},
                "baseline": {name: _public(stats) for name, stats in baseline.items()},
                "promoted": promoted,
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
