#!/usr/bin/env python3
"""Post-selection audit for the causal ranked top/bottom experiment."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

import ranked_top_bottom_research as r


HERE = Path(__file__).resolve().parent
OUT = HERE / "results_ranked"
EVENTS = pd.read_csv(OUT / "ranked_candidate_events.csv")
CACHE = np.load(OUT / "ranked_labels_and_exits.npz")
LABELS = CACHE["labels"]
EXITS = CACHE["exits"]
AUDIT = json.loads(r.AUDIT.read_text(encoding="utf-8"))
DEV_END = int(AUDIT["development_end_exclusive_ms"])
DATA_END = int(EVENTS.signal_time.max()) + r.STEP_MS
PURGE = r.PURGE_BARS * r.STEP_MS
TRAIN_MASK = (EVENTS.signal_time.to_numpy(np.int64) >= int(AUDIT["study_start_ms"])) & (EVENTS.signal_time.to_numpy(np.int64) < DEV_END - PURGE)


def candidate_metrics() -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    event_times = EVENTS.signal_time.to_numpy(np.int64)
    for config_index, config in enumerate(r.EXIT_CONFIGS):
        for spec in r.STRUCTURES:
            structure = spec["id"]
            train_indices = np.flatnonzero(TRAIN_MASK & (EVENTS.structure_id.to_numpy() == structure))
            model, train_score, _ = r.fit_ranker(EVENTS, LABELS, train_indices, config_index)
            eval_end = DATA_END - int(config["hold"]) * r.STEP_MS
            oos_indices = np.flatnonzero((event_times >= DEV_END) & (event_times < eval_end) & (EVENTS.structure_id.to_numpy() == structure))
            oos_score = r.predict(model, EVENTS, oos_indices)
            for state in r.STATE_MODES:
                state_train = TRAIN_MASK & (EVENTS.structure_id.to_numpy() == structure) & r.state_mask(EVENTS, state) & np.isfinite(train_score)
                if state_train.sum() < 100:
                    continue
                for quantile in r.SCORE_QUANTILES:
                    threshold = float(np.quantile(train_score[state_train], quantile))
                    mask = r.make_candidate_mask(EVENTS, structure, state, oos_score, threshold)
                    eval_end = DATA_END - int(config["hold"]) * r.STEP_MS
                    metric = r.metric_for_mask(EVENTS, LABELS, EXITS, mask, config_index, DEV_END, eval_end)
                    rows.append({
                        "structure_id": structure, "state_mode": state, "score_quantile": quantile,
                        "config_index": config_index, "exit_name": config["name"], "score_threshold": threshold,
                        **metric,
                    })
            print(f"audited {config['name']} {structure}", flush=True)
    result = pd.DataFrame(rows)
    result.to_csv(OUT / "ranked_oos_all_candidates.csv", index=False)
    return result


def selected_trade_audit() -> None:
    selected = json.loads((OUT / "ranked_selection.json").read_text(encoding="utf-8"))["selected"]
    structure = selected["structure_id"]
    state = selected["state_mode"]
    config_index = int(selected["config_index"])
    train_indices = np.flatnonzero(TRAIN_MASK & (EVENTS.structure_id.to_numpy() == structure))
    model, train_score, _ = r.fit_ranker(EVENTS, LABELS, train_indices, config_index)
    state_train = TRAIN_MASK & (EVENTS.structure_id.to_numpy() == structure) & r.state_mask(EVENTS, state) & np.isfinite(train_score)
    threshold = float(np.quantile(train_score[state_train], float(selected["score_quantile"])))
    eval_end = DATA_END - int(r.EXIT_CONFIGS[config_index]["hold"]) * r.STEP_MS
    oos_indices = np.flatnonzero((EVENTS.signal_time.to_numpy(np.int64) >= DEV_END) & (EVENTS.signal_time.to_numpy(np.int64) < eval_end) & (EVENTS.structure_id.to_numpy() == structure))
    score = r.predict(model, EVENTS, oos_indices)
    mask = r.make_candidate_mask(EVENTS, structure, state, score, threshold)
    # Apply exactly the same chronological same-symbol non-overlap rule and
    # retain the score/features for failure analysis.
    idx = np.flatnonzero(mask)
    idx = idx[np.isfinite(LABELS[idx, config_index])]
    order = np.lexsort((EVENTS.side.to_numpy()[idx], EVENTS.symbol.to_numpy()[idx], EVENTS.signal_time.to_numpy()[idx]))
    idx = idx[order]
    accepted: list[int] = []
    next_free: dict[str, int] = {}
    for row_index in idx:
        symbol = str(EVENTS.symbol.iloc[row_index])
        if int(EVENTS.entry_idx.iloc[row_index]) <= next_free.get(symbol, -1):
            continue
        accepted.append(int(row_index))
        next_free[symbol] = int(EXITS[row_index, config_index])
    trade = EVENTS.iloc[accepted].copy()
    trade["net_pct"] = LABELS[np.asarray(accepted, dtype=np.int64), config_index] * 100.0
    trade["score"] = score[np.asarray(accepted, dtype=np.int64)]
    trade["signal_day"] = pd.to_datetime(trade.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    trade.sort_values("signal_time").to_csv(OUT / "ranked_selected_oos_trades.csv", index=False)
    trade.sort_values("net_pct").head(100).to_csv(OUT / "ranked_selected_oos_worst100.csv", index=False)
    by_side = trade.groupby("side", as_index=False).agg(
        trades=("net_pct", "size"), wins=("net_pct", lambda x: int((x > 0).sum())),
        net_pct=("net_pct", "sum"), mean_net_pct=("net_pct", "mean"), worst_trade_pct=("net_pct", "min"),
    )
    by_day = trade.groupby("signal_day", as_index=False).agg(
        trades=("net_pct", "size"), wins=("net_pct", lambda x: int((x > 0).sum())),
        net_pct=("net_pct", "sum"), worst_trade_pct=("net_pct", "min"),
    )
    by_side.to_csv(OUT / "ranked_selected_oos_by_side.csv", index=False)
    by_day.to_csv(OUT / "ranked_selected_oos_by_day.csv", index=False)
    print("selected trade audit", json.dumps({"trades": len(trade), "by_side": by_side.to_dict("records"), "worst": trade.head(10).to_dict("records")}, default=str), flush=True)


def main() -> None:
    # The previous file, if any, may have included incomplete holding days.
    # Recompute with the per-exit complete-window endpoint.
    result = candidate_metrics()
    print("best OOS by net with frequency", flush=True)
    print(result[result.signals_min_day >= 50].sort_values(["net_sum_pct", "win_rate_pct"], ascending=False).head(30).to_string(index=False), flush=True)
    print("best OOS by net with frequency and win", flush=True)
    print(result[(result.signals_min_day >= 50) & (result.win_rate_pct >= 70)].sort_values(["net_sum_pct", "max_drawdown_pct"], ascending=[False, True]).head(30).to_string(index=False), flush=True)
    selected_trade_audit()


if __name__ == "__main__":
    main()
