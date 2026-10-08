#!/usr/bin/env python3
"""V240: identity-corrected on-chain rank on the frozen V189 route.

V220 used Ethereum WBTC and WETH as two proxy feeds.  That is not the same
identity as BTCUSDT/ETHUSDT: the corrected feed uses Ethereum WBTC only as
the explicitly labelled BTC proxy and Ethereum native ETH for ETHUSDT.  The
rank rule itself is deliberately unchanged and low-dimensional, so this
probe isolates the address/asset correction rather than introducing a new
model search.

Native Bitcoin mainnet is not silently replaced by WBTC.  Binance Web3's
public candle file available in this workspace has WBTC as the BTC proxy;
the asset identity and the proxy limitation are recorded in the metadata.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import probe_v220_onchain_direction_rank_v189 as v220  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v240"
IDENTITY_PATH = MODULE_DIR / "data_onchain_v143" / "native_asset_identity_v143.json"
PROXY_PATH = MODULE_DIR / "data_onchain" / "10m" / "onchain_features_10m_v113.csv"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")


def _audit_identity() -> dict:
    identity = json.loads(IDENTITY_PATH.read_text(encoding="utf-8"))
    assets = identity["assets"]
    btc = assets["BTCUSDT"]
    eth = assets["ETHUSDT"]
    if btc["catalog_address"] is not None:
        raise RuntimeError("BTC native asset must not have a fake EVM contract")
    if not btc["native_address_flag"] or btc["chain_id"] != "CT_0":
        raise RuntimeError("BTC native identity audit failed")
    if eth["catalog_address"] != "0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE":
        raise RuntimeError("ETH native catalog sentinel audit failed")
    if not eth["native_address_flag"] or eth["chain_id"] != "1":
        raise RuntimeError("ETH native identity audit failed")
    return identity


def _load_frames() -> dict[str, pd.DataFrame]:
    # Reuse V220's frame construction and simulation code, but force the
    # corrected on-chain file before loading it.
    v220.PROXY_PATH = PROXY_PATH
    return v220._attach_proxy(v220._load_frames(), v220._load_proxy())


def _run_candidate(frame: pd.DataFrame, feature: int | None):
    if feature is None:
        return v220._control(frame)
    return v220._candidate(frame, feature)


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    identity = _audit_identity()
    frames = _load_frames()

    candidates = [("control_v189", None)] + [
        (f"identity_corrected_onchain_signed_ret{feature}_rank", feature)
        for feature in v220.FEATURES
    ]

    inner_rows: list[dict] = []
    for name, feature in candidates:
        stats, _ = _run_candidate(frames["validation_first_early"], feature)
        inner_rows.append(
            {
                "candidate": name,
                "feature": feature if feature is not None else "none",
                **v220._prefix("stats", stats),
            }
        )
    inner = pd.DataFrame(inner_rows)
    eligible = inner[inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)]
    pool = eligible if not eligible.empty else inner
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
        candidate_stats, audit = _run_candidate(frames[holdout], selected_feature)
        baseline_stats, _ = v220._control(frames[holdout])
        audits[holdout] = audit
        outer_rows.append(
            {
                "candidate": selected_name,
                "holdout": holdout,
                **v220._prefix("candidate", candidate_stats),
                **v220._prefix("baseline_v189", baseline_stats),
            }
        )
    outer = pd.DataFrame(outer_rows)

    # Persist the full low-dimensional outer frontier as well as the nested
    # selected comparison, so a control win is visible rather than hidden by
    # the selected-only report.
    frontier_rows: list[dict] = []
    for name, feature in candidates:
        for holdout in HOLDOUTS:
            candidate_stats, _ = _run_candidate(frames[holdout], feature)
            baseline_stats, _ = v220._control(frames[holdout])
            frontier_rows.append(
                {
                    "candidate": name,
                    "holdout": holdout,
                    **v220._prefix("candidate", candidate_stats),
                    "baseline_failed_campaigns": baseline_stats["failed_campaigns"],
                    "baseline_initial_signals_per_day": baseline_stats["initial_signals_per_day"],
                }
            )
    pd.DataFrame(frontier_rows).to_csv(
        RESULTS_DIR / "outer_candidate_frontier_v240.csv", index=False, encoding="utf-8-sig"
    )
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
    promoted = selected_name if guard and zero_five_loss else "baseline_v189"

    inner["selected_on_early_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(RESULTS_DIR / "nested_early_frontier_v240.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v240.csv", index=False, encoding="utf-8-sig")
    for holdout, audit in audits.items():
        output = audit.copy()
        output.insert(0, "configuration", selected_name)
        output.to_csv(RESULTS_DIR / f"signal_audit_{holdout}_v240.csv", index=False, encoding="utf-8-sig")

    rank_changes: dict[str, int] = {}
    rank_rows: dict[str, int] = {}
    for name, frame in frames.items():
        if selected_feature is None:
            rank_changes[name] = 0
            rank_rows[name] = 0
        else:
            prepared = v220._prepare_rank(frame, selected_feature)
            rank_changes[name] = int(prepared["onchain_rank_changes"])
            rank_rows[name] = int(prepared["onchain_rank_candidate_rows"])

    metadata = {
        "identity_audit_file": str(IDENTITY_PATH),
        "asset_identity": identity,
        "onchain_feature_file": str(PROXY_PATH),
        "onchain_mapping": {
            "BTCUSDT": "Ethereum WBTC proxy only; not native Bitcoin mainnet",
            "ETHUSDT": "Ethereum native ETH catalog asset",
        },
        "onchain_quality_rule": "asset-specific oc_valid_5 == 1; no forward fill",
        "features": list(v220.FEATURES),
        "base_route": "V189 any_after2 margin 0.06",
        "selection_segment": "validation_first_early",
        "training_is_strictly_prior": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "selected_feature": selected_feature,
        "rank_change_counts_by_segment": rank_changes,
        "rank_candidate_rows_by_segment": rank_rows,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": promoted,
    }
    (RESULTS_DIR / "run_metadata_v240.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m资产身份纠正后的链上排序探针 V240",
        "",
        "V240只修正V220的资产映射：BTCUSDT使用Ethereum WBTC作为明确标注的BTC代理，ETHUSDT使用Ethereum原生ETH；没有把WETH当成ETHUSDT，也没有把WBTC冒充原生BTC。原生BTC主网在当前Binance Web3公开K线数据中没有被伪造补齐。",
        "V189的首单门槛、any_after2/margin=0.06补仓、单槽一单、等待结算和最多5次总尝试全部冻结；链上只用于同槽已有合格候选的低维资产排序，数据缺失或质量不通过时回退V189。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；四段五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        f"链上身份审计文件：`{IDENTITY_PATH}`；输入文件：`{PROXY_PATH}`。",
        "完整早期前沿见 `nested_early_frontier_v240.csv`；外层逐战役比较见 `nested_outer_comparison_v240.csv`。",
        "全部链上候选的外层结果见 `outer_candidate_frontier_v240.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V240.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "selected_feature": selected_feature,
                "outer_guard": guard,
                "zero_five_loss_on_outer": zero_five_loss,
                "promoted": promoted,
                "rank_change_counts_by_segment": rank_changes,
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
