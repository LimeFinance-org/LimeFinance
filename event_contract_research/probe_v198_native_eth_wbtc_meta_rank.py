#!/usr/bin/env python3
"""V198: correct native-ETH + WBTC-proxy on-chain meta-rank audit.

V197 intentionally tested the WETH/WBTC double-proxy table and found no
increment.  This wrapper repeats the same frozen, causal experiment with the
correct local identity combination: native Ether on Ethereum for ETHUSDT and
Ethereum WBTC only as the explicitly labelled BTCUSDT proxy.  It reuses the
V197 implementation so the model family, features, selection and simulator
cannot silently change between address variants.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import probe_v197_proxy_onchain_meta_rank as v197  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v198"
PROXY_PATH = MODULE_DIR / "data_onchain" / "10m" / "onchain_features_10m_v113.csv"


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = v197._load_frames()
    proxy = pd.read_csv(PROXY_PATH, parse_dates=["event_time"])
    proxy["event_time"] = pd.to_datetime(proxy["event_time"], utc=True)
    proxy = proxy.sort_values("event_time").drop_duplicates("event_time").reset_index(drop=True)
    missing = [name for name in v197.PROXY_FEATURES[:-2] if name not in proxy.columns]
    if missing:
        raise RuntimeError(f"proxy feature columns missing: {missing}")

    attached = {name: v197._attach_proxy(frame, proxy) for name, frame in frames.items()}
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
        for kind in v197.MODEL_KINDS:
            result = v197._fit_predict_proxy(train_frames, attached[target], kind)
            result.loc[result["onchain_available"].eq(0), "meta_p_correct"] = result.loc[
                result["onchain_available"].eq(0), "p_correct__blend_candidate"
            ]
            scored[target][kind] = result
            print(
                json.dumps(
                    {
                        "status": "native_eth_proxy_btc_meta_fit",
                        "target": target,
                        "kind": kind,
                        "evaluation_rows": int(len(result)),
                        "available_rows": int(result["onchain_available"].sum()),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )

    inner_rows: list[dict] = []
    for kind in v197.MODEL_KINDS:
        for alpha in v197.ALPHAS:
            stats = v197._simulate(scored["validation_first_late"][kind], alpha)
            inner_rows.append(
                {
                    "candidate": f"{kind}_native_eth_wbtc_proxy_a{alpha:.2f}",
                    "kind": kind,
                    "alpha": float(alpha),
                    **_prefix("stats", stats),
                }
            )
    inner = pd.DataFrame(inner_rows)
    eligible = inner[inner["stats_initial_signals_per_day"].ge(v197.TARGET_INITIAL_PER_DAY)].copy()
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

    rows: list[dict] = []
    for holdout in v197.HOLDOUTS:
        candidate = v197._simulate(scored[holdout][selected_kind], selected_alpha)
        baseline = v197._simulate(frames[holdout], 0.0)
        rows.append(
            {
                "candidate": selected_name,
                "holdout": holdout,
                **_prefix("candidate", candidate),
                **_prefix("baseline_v189", baseline),
            }
        )
    outer = pd.DataFrame(rows)
    capacity_ok = bool(outer["candidate_initial_signals_per_day"].ge(v197.TARGET_INITIAL_PER_DAY).all())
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
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(RESULTS_DIR / "nested_selection_frontier_v198.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v198.csv", index=False, encoding="utf-8-sig")
    metadata = {
        "asset_identity": {
            "BTCUSDT": {
                "asset": "Wrapped BTC",
                "chain_id": "1",
                "contract_address": "0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599",
                "proxy_only": True,
            },
            "ETHUSDT": {
                "asset": "Ether",
                "chain_id": "1",
                "catalog_sentinel": "0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE",
                "token_id": "NT_1",
                "native": True,
            },
        },
        "native_btc_not_substituted": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": v197.MAX_ATTEMPTS,
        "max_topups": v197.MAX_ATTEMPTS - 1,
        "base_route": "V189 any_after2 margin 0.06",
        "training_is_strictly_prior": True,
        "proxy_available_rows_by_target": availability,
        "selected_candidate": selected_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if guard else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v198.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    report = [
        "# 严格10m原生ETH + WBTC代理链上正确性排序探针 V198",
        "",
        "V198使用正确的资产组合：ETHUSDT为Ethereum原生Ether，BTCUSDT只使用明确标注的Ethereum WBTC代理；没有BTC主网原生链上数据时不作替换。链上字段只排序冻结V189已合格首单，缺失时逐行回退V189。",
        f"留出选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{selected_name if guard else 'baseline_v189'}`。",
        f"五笔全错外层硬门槛：`{'PASS' if zero_five_loss else 'FAIL'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "选择前沿见 `nested_selection_frontier_v198.csv`；外层比较见 `nested_outer_comparison_v198.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V198.md").write_text("\n".join(report) + "\n", encoding="utf-8")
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
