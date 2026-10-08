#!/usr/bin/env python3
"""Causal ranker test with completed-BTC market-regime features."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import causal_model_selection as cms
from aux_rich_ranker import FEATURES as BASE_FEATURES, load_events


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results_market"
RESULTS.mkdir(parents=True, exist_ok=True)
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
BASE_RESULTS = HERE / "results"
EVAL_RESULTS = ROOT / "strategy_ranked_mtf" / "results_micro"
EVAL_DATA = ROOT / "kline_rolling_round5_day1"
AUX_DATA = ROOT / "kline_1mos"
STEP = 180_000
CONFIGS_TO_TEST = (9, 11, 12)
VARIANT = "xendcg"
MARKET_FEATURES = [
    "btc3_stack", "btc3_slope34", "btc3_slope80", "btc3_ret15", "btc3_ret60", "btc3_ret240", "btc3_atr_pct",
    "btc15_stack", "btc15_slope34", "btc15_slope80", "btc15_ret4", "btc15_ret16", "btc15_atr_pct",
]


def _ema(values: np.ndarray, length: int) -> np.ndarray:
    return pd.Series(values).ewm(span=length, adjust=False).mean().to_numpy()


def _market_frame(path: Path, interval: str) -> pd.DataFrame:
    f = pd.read_csv(path / interval / f"BTCUSDT_{interval}.csv")
    close = f.close.to_numpy(float)
    high = f.high.to_numpy(float)
    low = f.low.to_numpy(float)
    prev = np.roll(close, 1)
    prev[0] = close[0]
    tr = np.maximum(high - low, np.maximum(np.abs(high - prev), np.abs(low - prev)))
    atr = pd.Series(tr).ewm(span=14, adjust=False).mean().to_numpy()
    safe = np.where(atr > 0, atr, np.maximum(close * 1e-8, 1e-12))
    e34, e60, e80, e200 = (_ema(close, n) for n in (34, 60, 80, 200))
    stack = ((close > e34) & (e34 > e60) & (e60 > e80) & (e80 > e200)).astype(float)
    stack -= ((close < e34) & (e34 < e60) & (e60 < e80) & (e80 < e200)).astype(float)
    slope34 = np.zeros(len(close), float)
    slope80 = np.zeros(len(close), float)
    look = 5
    slope34[look:] = (e34[look:] - e34[:-look]) / safe[look:]
    slope80[look:] = (e80[look:] - e80[:-look]) / safe[look:]
    result = pd.DataFrame({"close_time": f.close_time.astype("int64"), "stack": stack, "slope34": slope34, "slope80": slope80, "atr_pct": atr / close})
    for n in (5, 20, 80, 240):
        result[f"ret{n}"] = np.log(close / np.roll(close, n))
        result.loc[: n - 1, f"ret{n}"] = 0.0
    return result


def augment(frame: pd.DataFrame, data_root: Path) -> pd.DataFrame:
    out = frame.copy()
    # signal_time is the open time of the 3m signal bar; its close is the
    # latest information available when the signal is emitted.
    signal_close = out.signal_time.to_numpy("int64") + STEP - 1
    fast = _market_frame(data_root, "3m")
    slow = _market_frame(data_root, "15m")
    left = pd.DataFrame({"_row": np.arange(len(out), dtype=np.int64), "signal_close": signal_close})
    joined = pd.merge_asof(left.sort_values("signal_close"), fast.sort_values("close_time"), left_on="signal_close", right_on="close_time", direction="backward")
    joined = pd.merge_asof(joined.sort_values("signal_close"), slow.sort_values("close_time"), left_on="signal_close", right_on="close_time", direction="backward", suffixes=("_3", "_15"))
    joined = joined.sort_values("_row").reset_index(drop=True)
    if joined["stack_3"].isna().any() or joined["stack_15"].isna().any():
        raise RuntimeError(f"missing BTC market feature for {len(out)} events")
    out["btc3_stack"] = joined.stack_3.to_numpy(float)
    out["btc3_slope34"] = joined.slope34_3.to_numpy(float)
    out["btc3_slope80"] = joined.slope80_3.to_numpy(float)
    out["btc3_ret15"] = joined.ret5_3.to_numpy(float)
    out["btc3_ret60"] = joined.ret20_3.to_numpy(float)
    out["btc3_ret240"] = joined.ret80_3.to_numpy(float)
    out["btc3_atr_pct"] = joined.atr_pct_3.to_numpy(float)
    out["btc15_stack"] = joined.stack_15.to_numpy(float)
    out["btc15_slope34"] = joined.slope34_15.to_numpy(float)
    out["btc15_slope80"] = joined.slope80_15.to_numpy(float)
    out["btc15_ret4"] = joined.ret5_15.to_numpy(float)
    out["btc15_ret16"] = joined.ret20_15.to_numpy(float)
    out["btc15_atr_pct"] = joined.atr_pct_15.to_numpy(float)
    # Directional agreement with the market is represented explicitly for the
    # side-specific ranker; no current/future price is used beyond the close.
    for col in ("btc3_stack", "btc3_slope34", "btc3_slope80", "btc15_stack", "btc15_slope34", "btc15_slope80"):
        out[col] = out[col].to_numpy(float) * out.side.to_numpy(float)
    return out


def main() -> None:
    cms.FEATURES = BASE_FEATURES + MARKET_FEATURES
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    aux_events = augment(load_events(), AUX_DATA)
    aux_labels = np.load(BASE_RESULTS / "aux_labels.npz")["labels"]
    eval_events = augment(pd.read_csv(EVAL_RESULTS / "micro_candidate_events.csv"), EVAL_DATA)
    cache = np.load(ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz")
    eval_labels, eval_exits = cache["labels"], cache["exits"]
    configs = [(risk, hold) for risk in cms.base.RISKS for hold in cms.base.HOLDS]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    policies = [(mode, raw) for mode in ("global", "hour", "side", "hour_side") for raw in (200, 300, 400)]
    rows: list[dict[str, object]] = []
    for config_index in CONFIGS_TO_TEST:
        _, hold = configs[config_index]
        purge = (hold + 1) * STEP
        for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
            cutoff = train_end - purge
            aux_train = aux_events[(aux_events.signal_time >= train_start) & (aux_events.signal_time < cutoff)]
            eval_train = eval_events[(eval_events.signal_time >= train_start) & (eval_events.signal_time < cutoff)].copy()
            eval_train["_score_pos"] = np.arange(len(eval_train), dtype=np.int64)
            train = pd.concat([aux_train, eval_train], ignore_index=True)
            train_y = np.concatenate([
                aux_labels[aux_train._aux_original_index.to_numpy("int64"), config_index] > 0,
                eval_labels[eval_train.index, config_index] > 0,
            ]).astype(np.int8)
            models = cms.train_models(train, train_y, VARIANT)
            history_scores = cms.score_models(models, eval_train)
            validation_scores = cms.score_models(models, eval_events)
            for mode, raw in policies:
                thresholds = cms.calibrate_thresholds(eval_train, history_scores, raw, mode)
                metric = cms.select_causal(
                    eval_events, validation_scores, eval_labels[:, config_index], eval_exits[:, config_index],
                    train_end, val_end, thresholds, mode,
                )
                rows.append({
                    "variant": VARIANT, "feature_set": "rich_micro_mtf_plus_completed_BTC_3m_15m",
                    "config_index": config_index, "risk_pct": configs[config_index][0] * 100,
                    "hold_3m_bars": hold, "mode": mode, "raw_per_day": raw, "fold": fold_index,
                    **metric,
                })
            print(f"finished market config {config_index} fold {fold_index}", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "development_folds.csv", index=False)
    summary = frame.groupby(
        ["variant", "feature_set", "config_index", "risk_pct", "hold_3m_bars", "mode", "raw_per_day"], as_index=False,
    ).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"),
        mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= 50
    eligible = summary[summary.eligible_frequency]
    selected = eligible.sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct"], ascending=[False, False, False], kind="stable",
    ).iloc[0] if not eligible.empty else summary.sort_values("min_net_sum_pct", ascending=False).iloc[0]
    summary["selected_for_oos"] = (
        (summary.config_index == selected.config_index) & (summary.mode == selected.mode) &
        (summary.raw_per_day == selected.raw_per_day)
    )
    summary.to_csv(RESULTS / "development_summary.csv", index=False)
    output = {
        "status": "PASS" if not eligible.empty else "NO_FREQUENCY_PASS",
        "selected_config_index": int(selected["config_index"]), "risk_pct": float(selected["risk_pct"]),
        "hold_3m_bars": int(selected["hold_3m_bars"]), "selected_mode": str(selected["mode"]),
        "selected_raw_per_day": int(selected["raw_per_day"]), "feature_count": len(cms.FEATURES),
        "selection_rule": "three purged chronological development folds only",
        "development_selected": selected.to_dict(), "real_orders_allowed": False,
    }
    (RESULTS / "selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
