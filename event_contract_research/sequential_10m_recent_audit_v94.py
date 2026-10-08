#!/usr/bin/env python3
"""V94: fresh recent-data audit of the frozen V93 10m policy.

This script does not select a policy on the new data.  It appends the
independently downloaded recent 1m extension in memory, retrains the same
causal 14-day HistGB/LGBM models, freezes the V93 threshold schedule, and
audits the next completed recent window.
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

import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_rolling_optimizer_v62 as v62  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v94"
RECENT_MANIFEST = MODULE_DIR / "data_recent" / "manifest_recent.json"
SYMBOLS = ("BTCUSDT", "ETHUSDT")
HORIZON = 10
WINDOW_DAYS = 14


def _load_raw(symbol: str) -> pd.DataFrame:
    columns = [
        "open_time", "open", "high", "low", "close", "volume",
        "quote_vol", "trades", "taker_buy_base", "taker_buy_quote",
    ]
    frames = []
    for root in (MODULE_DIR / "data", MODULE_DIR / "data_recent"):
        path = root / "1m" / f"{symbol}_1m.csv"
        if not path.exists():
            continue
        frame = pd.read_csv(path, usecols=columns)
        frames.append(frame)
    if not frames:
        raise FileNotFoundError(symbol)
    raw = pd.concat(frames, ignore_index=True)
    raw["dt"] = pd.to_datetime(raw["open_time"], unit="ms", utc=True)
    raw = raw.sort_values("dt").drop_duplicates("dt").set_index("dt")
    raw = raw.drop(columns=["open_time"]).astype(float)
    gaps = raw.index.to_series().diff().dropna()
    if not gaps.eq(pd.Timedelta(minutes=1)).all():
        raise RuntimeError(f"{symbol}: extended 1m data has a timestamp gap")
    return raw


def _build_events() -> pd.DataFrame:
    raw_by_symbol = {symbol: _load_raw(symbol) for symbol in SYMBOLS}
    bars_by_symbol = {
        symbol: {
            horizon: v21.v12.aggregate_bars_with_flow(raw_by_symbol[symbol], horizon)
            for horizon in (10, 30, 60)
        }
        for symbol in SYMBOLS
    }
    frames = []
    for symbol in SYMBOLS:
        frame = v21.build_events_v21(
            symbol,
            HORIZON,
            raw_by_symbol[symbol],
            bars_by_symbol,
        )
        frames.append(frame)
        print(
            json.dumps({"built": True, "symbol": symbol, "horizon": HORIZON, "rows": len(frame)}),
            flush=True,
        )
    return pd.concat(frames, ignore_index=True).sort_values(
        ["event_time", "symbol"]
    ).reset_index(drop=True)


def _blend_predictions(events: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    hist = v62._dynamic_predictions(
        events,
        v21.FEATURE_COLUMNS,
        start,
        end,
        "hist",
        WINDOW_DAYS,
    )
    lgbm = v62._dynamic_predictions(
        events,
        v21.FEATURE_COLUMNS,
        start,
        end,
        "lgbm",
        WINDOW_DAYS,
    )
    keys = ["event_time", "symbol"]
    output = hist[keys + ["label", "future_return", "cross_return_diff_48", "p_up"]].merge(
        lgbm[keys + ["p_up"]], on=keys, suffixes=("_hist", "_lgbm"), validate="one_to_one"
    )
    p_up = 0.75 * output.pop("p_up_hist") + 0.25 * output.pop("p_up_lgbm")
    output["p_up__blend_candidate"] = p_up
    output["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
    output["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
    return output.sort_values(keys).reset_index(drop=True)


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    metadata = json.loads(RECENT_MANIFEST.read_text(encoding="utf-8"))
    start = pd.Timestamp(metadata["start_time_utc"])
    end = pd.Timestamp(metadata["end_time_utc"])
    events = _build_events()
    predictions = _blend_predictions(events, start, end)
    policy = next(
        item for item in v92.POLICIES
        if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
    )
    stats, audit = v92._simulate(predictions, policy, with_routes=True)
    audit.insert(0, "policy", policy["name"])
    audit.to_csv(RESULTS_DIR / "signal_audit_recent_v94.csv", index=False, encoding="utf-8-sig")
    predictions.to_csv(RESULTS_DIR / "predictions_recent_v94.csv", index=False, encoding="utf-8-sig")
    report = [
        "# V94 最新近期窗口审计",
        "",
        "V94不在近期窗口重新选择策略，而是用扩展历史因果重训V93同款14天HistGB/LGBM模型，并冻结V93门槛规则。",
        "",
        pd.DataFrame([stats]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "逐战役审计：`signal_audit_recent_v94.csv`；预测缓存：`predictions_recent_v94.csv`。",
        "",
        "近期窗口是新增样本审计，不改变旧OOS的选择结果；未完成边界战役不计为五连错。",
    ]
    (RESULTS_DIR / "REPORT_V94.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v94.json").write_text(
        json.dumps(
            {
                "recent_manifest": str(RECENT_MANIFEST),
                "start_time_utc": start.isoformat(),
                "end_time_utc": end.isoformat(),
                "horizon_minutes": HORIZON,
                "model": "14-day causal HistGB 75% + LGBM 25%",
                "frozen_policy": policy,
                "stats": stats,
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    print(json.dumps({"status": "PASS", "stats": stats}, ensure_ascii=False, indent=2, default=str), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
