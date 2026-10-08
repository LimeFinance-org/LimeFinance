#!/usr/bin/env python3
"""V220: address-audited on-chain direction rank inside the frozen V189 route.

V220 tests one narrow, predeclared hypothesis: when the frozen V189 initial
selector has more than one eligible BTC/ETH candidate in the same 10-minute
slot, prefer the asset whose verified Web3 proxy return supports the model's
predicted direction more strongly.  It never changes the model direction,
threshold, retry route, order cadence, or five-total-attempt controller.

The source is deliberately labelled as Ethereum WBTC and Ethereum WETH
proxies.  It is not native Bitcoin mainnet data and it is not native ETH.
Rows whose own proxy candle fails the audited ``oc_valid_5`` quality flag are
left at the exact V189 asset choice.  This keeps sparse data from silently
becoming a signal and makes missing recent on-chain rows a fallback state.

The three tested features (1, 3 and 6 completed on-chain 10m returns) are
declared before the chronological outer holdouts are replayed.  Selection is
made only on the earliest validation sub-segment.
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
import probe_v189_asset_switch_margin as v189  # noqa: E402
import sequential_10m_hedged_retry_v162 as v162  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v220"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
FEATURES = (1, 3, 6)
PROXY_PATH = MODULE_DIR / "data_onchain_v142" / "10m" / "onchain_features_10m_v113.csv"

# Capture the exact V189/V166 preparation before the simulation monkeypatches
# it for a candidate.  The fallback and retry preparation therefore remain
# identical across control and candidate runs.
ORIGINAL_PREPARE = v173.v166._prepare_with_fallback

ASSET_IDENTITY = {
    "BTCUSDT": {
        "chain_id": "1",
        "contract_address": "0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599",
        "name": "Wrapped BTC",
        "symbol": "WBTC",
        "proxy_only": True,
    },
    "ETHUSDT": {
        "chain_id": "1",
        "contract_address": "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
        "name": "Wrapped Ether",
        "symbol": "WETH",
        "proxy_only": True,
    },
}

PROXY_COLUMNS = (
    "btc_oc_ret_1",
    "btc_oc_ret_3",
    "btc_oc_ret_6",
    "btc_oc_valid_5",
    "btc_coverage",
    "btc_last_observation_age_min",
    "eth_oc_ret_1",
    "eth_oc_ret_3",
    "eth_oc_ret_6",
    "eth_oc_valid_5",
    "eth_coverage",
    "eth_last_observation_age_min",
)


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


def _load_proxy() -> pd.DataFrame:
    if not PROXY_PATH.exists():
        raise FileNotFoundError(PROXY_PATH)
    proxy = pd.read_csv(PROXY_PATH, parse_dates=["event_time"])
    proxy["event_time"] = pd.to_datetime(proxy["event_time"], utc=True)
    missing = [name for name in PROXY_COLUMNS if name not in proxy.columns]
    if missing:
        raise RuntimeError(f"missing audited proxy columns: {missing}")
    return proxy[["event_time", *PROXY_COLUMNS]].sort_values("event_time").drop_duplicates(
        "event_time"
    ).reset_index(drop=True)


def _attach_proxy(frames: dict[str, pd.DataFrame], proxy: pd.DataFrame) -> dict[str, pd.DataFrame]:
    output: dict[str, pd.DataFrame] = {}
    for name, frame in frames.items():
        work = frame.copy()
        work["event_time"] = pd.to_datetime(work["event_time"], utc=True)
        work = work.merge(proxy, on="event_time", how="left", validate="many_to_one")
        output[name] = work.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    return output


def _initial_eligible(prepared: dict, time_index: int) -> np.ndarray:
    """Return every raw V92 initial candidate, not only the top-score row."""

    context = prepared["context"]
    lo = int(context.starts[time_index])
    hi = int(context.ends[time_index])
    symbols = context.symbols[lo:hi]
    scores = prepared["scores"][lo:hi]
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")[lo:hi]
    thresholds = np.asarray(
        [float(v162.POLICY["initial_thresholds"][str(symbol)]) for symbol in symbols],
        dtype=float,
    )
    hour_block = int(context.times[time_index].hour // 4)
    for adjustment in v162.POLICY["adjustments"]:
        if int(adjustment["hour_block_utc"]) == hour_block:
            thresholds[symbols == str(adjustment["symbol"])] += float(adjustment["delta"])
    return np.flatnonzero(
        gate & np.isfinite(scores) & (scores >= thresholds)
    ).astype(int)


def _support(prepared: dict, row_index: int, feature: int) -> float:
    """Return signed proxy return; positive means support for model direction."""

    context = prepared["context"]
    row = context.frame.iloc[int(row_index)]
    symbol = str(context.symbols[int(row_index)])
    prefix = "btc" if symbol == "BTCUSDT" else "eth"
    value = pd.to_numeric(row.get(f"{prefix}_oc_ret_{feature}"), errors="coerce")
    valid = pd.to_numeric(row.get(f"{prefix}_oc_valid_5"), errors="coerce")
    if not np.isfinite(value) or int(valid) != 1:
        return float("nan")
    direction = int(prepared["base_preds"][int(row_index)])
    return float((2.0 * direction - 1.0) * value)


def _prepare_rank(frame: pd.DataFrame, feature: int) -> dict:
    prepared = ORIGINAL_PREPARE(frame)
    # V166 fallback candidates are intentionally not re-ranked: they are a
    # capacity repair when V92 has no consensus candidate.  Only ordinary V92
    # slots with at least two eligible assets are eligible for this probe.
    raw = v92._prepare(frame, v162.POLICY)
    raw_initial = raw["initial_candidates"]
    initial = prepared["initial_candidates"].copy()
    changed = 0
    available_candidate_rows = 0
    for time_index in range(prepared["context"].n_times):
        if int(raw_initial[time_index]) < 0:
            continue
        choices = _initial_eligible(prepared, time_index)
        if len(choices) < 2:
            continue
        values = np.asarray(
            [_support(prepared, int(int(prepared["context"].starts[time_index]) + choice), feature) for choice in choices],
            dtype=float,
        )
        if not np.all(np.isfinite(values)):
            continue
        available_candidate_rows += int(len(choices))
        lo = int(prepared["context"].starts[time_index])
        scores = prepared["scores"][lo + choices]
        # First maximize signed on-chain support, then retain the frozen model
        # score as a deterministic tie-breaker.
        order = np.lexsort((-scores, -values))
        ranked = int(choices[int(order[0])])
        baseline = int(raw_initial[time_index] - lo)
        if ranked != baseline:
            initial[time_index] = lo + ranked
            changed += 1
    prepared["initial_candidates"] = initial
    prepared["onchain_rank_changes"] = int(changed)
    prepared["onchain_rank_candidate_rows"] = int(available_candidate_rows)
    return prepared


def _control(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)


def _candidate(frame: pd.DataFrame, feature: int) -> tuple[dict, pd.DataFrame]:
    old_prepare = v173.v166._prepare_with_fallback
    v173.v166._prepare_with_fallback = lambda work: _prepare_rank(work, feature)
    try:
        return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)
    finally:
        v173.v166._prepare_with_fallback = old_prepare


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _accuracy_buckets(audits: dict[str, pd.DataFrame]) -> pd.DataFrame:
    edges = [0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.62, 0.66, 0.70, 1.01]
    labels = [
        "0.50-0.52",
        "0.52-0.54",
        "0.54-0.56",
        "0.56-0.58",
        "0.58-0.60",
        "0.60-0.62",
        "0.62-0.66",
        "0.66-0.70",
        "0.70+",
    ]
    pieces: list[pd.DataFrame] = []
    for holdout, audit in audits.items():
        if audit.empty:
            continue
        work = audit.copy()
        work["score_bucket"] = pd.cut(
            pd.to_numeric(work["initial_p_correct"], errors="coerce"),
            bins=edges,
            labels=labels,
            right=False,
            include_lowest=True,
        )
        grouped = work.groupby("score_bucket", observed=False, dropna=False).agg(
            signals=("initial_time", "size"),
            first_correct=("first_correct", "sum"),
            first_accuracy=("first_correct", "mean"),
            five_loss_campaigns=("failure_after_5", "sum"),
            recovery_success=("success", "sum"),
        ).reset_index()
        grouped.insert(0, "holdout", holdout)
        pieces.append(grouped)
    return pd.concat(pieces, ignore_index=True) if pieces else pd.DataFrame()


def _availability(frames: dict[str, pd.DataFrame]) -> dict[str, dict[str, int]]:
    result: dict[str, dict[str, int]] = {}
    for name, frame in frames.items():
        result[name] = {}
        for asset, prefix in (("BTCUSDT", "btc"), ("ETHUSDT", "eth")):
            valid = pd.to_numeric(frame[f"{prefix}_oc_valid_5"], errors="coerce").eq(1)
            result[name][asset] = int(valid[frame["symbol"].eq(asset)].sum())
    return result


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _attach_proxy(_load_frames(), _load_proxy())

    candidates = [("control_v189", None)] + [
        (f"onchain_signed_ret{feature}_rank", feature) for feature in FEATURES
    ]
    inner_rows: list[dict] = []
    for name, feature in candidates:
        if feature is None:
            stats, _ = _control(frames["validation_first_early"])
        else:
            stats, _ = _candidate(frames["validation_first_early"], feature)
        inner_rows.append(
            {
                "candidate": name,
                "feature": feature if feature is not None else "none",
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
            "candidate",
        ],
        ascending=[True, True, False, False, True],
    ).iloc[0]
    selected_name = str(selected["candidate"])
    selected_feature = None if selected["feature"] == "none" else int(selected["feature"])

    outer_rows: list[dict] = []
    audits: dict[str, pd.DataFrame] = {}
    for holdout in HOLDOUTS:
        if selected_feature is None:
            candidate_stats, audit = _control(frames[holdout])
        else:
            candidate_stats, audit = _candidate(frames[holdout], selected_feature)
        baseline_stats, _ = _control(frames[holdout])
        audits[holdout] = audit
        outer_rows.append(
            {
                "candidate": selected_name,
                "holdout": holdout,
                **_prefix("candidate", candidate_stats),
                **_prefix("baseline_v189", baseline_stats),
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
    zero_five_loss = bool(outer["candidate_failed_campaigns"].eq(0).all())
    guard = bool(capacity_ok and no_worse and strict)
    promote = bool(guard and zero_five_loss)

    inner["selected_on_early_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(RESULTS_DIR / "nested_early_frontier_v220.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v220.csv", index=False, encoding="utf-8-sig")
    for holdout, audit in audits.items():
        output = audit.copy()
        output.insert(0, "configuration", selected_name)
        output.to_csv(RESULTS_DIR / f"signal_audit_{holdout}_v220.csv", index=False, encoding="utf-8-sig")
    buckets = _accuracy_buckets(audits)
    buckets.to_csv(RESULTS_DIR / "signal_accuracy_buckets_v220.csv", index=False, encoding="utf-8-sig")

    rank_change_counts: dict[str, int] = {}
    rank_candidate_rows: dict[str, int] = {}
    for name, frame in frames.items():
        if selected_feature is None:
            rank_change_counts[name] = 0
            rank_candidate_rows[name] = 0
        else:
            prepared = _prepare_rank(frame, selected_feature)
            rank_change_counts[name] = int(prepared["onchain_rank_changes"])
            rank_candidate_rows[name] = int(prepared["onchain_rank_candidate_rows"])

    metadata = {
        "asset_identity": ASSET_IDENTITY,
        "native_btc_not_substituted": True,
        "native_eth_not_substituted": True,
        "onchain_feature_file": str(PROXY_PATH),
        "onchain_quality_rule": "asset-specific oc_valid_5 == 1; no forward fill",
        "features": list(FEATURES),
        "base_route": "V189 any_after2 margin 0.06",
        "selection_segment": "validation_first_early",
        "training_is_strictly_prior": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "selected_feature": selected_feature,
        "proxy_valid_rows_by_segment": _availability(frames),
        "rank_change_counts_by_segment": rank_change_counts,
        "rank_candidate_rows_by_segment": rank_candidate_rows,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if promote else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v220.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m链上方向支持度排序探针 V220",
        "",
        "V220冻结V189首单门槛、any_after2/margin=0.06补仓、单槽一单、等待结算和最多5次总尝试；只在同一10m槽存在两个普通合格候选且两者链上质量均通过时，按资产自身已完成链上收益对模型方向的支持度重新排序。",
        "链上源严格标记为Ethereum WBTC与Ethereum WETH代理合约，不把它们称作原生BTC/ETH；BTC主网原生数据没有被静默替换。质量不通过或时间缺失时逐行回退V189。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；四段五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{selected_name if promote else 'baseline_v189'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "单信号准确率明细见 `signal_accuracy_buckets_v220.csv`；其中 `first_accuracy` 是首单历史命中率，不能解释为未来保证。",
        "完整早期前沿见 `nested_early_frontier_v220.csv`；外层逐战役比较见 `nested_outer_comparison_v220.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V220.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "selected_feature": selected_feature,
                "outer_guard": guard,
                "zero_five_loss_on_outer": zero_five_loss,
                "promoted": selected_name if promote else "baseline_v189",
                "rank_change_counts_by_segment": rank_change_counts,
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
