#!/usr/bin/env python3
"""Run the fixed 1m/3m/5m/15m Qlib experiment across frozen exits.

The exit grid is the one already declared in the earlier ranked research:
mid_cat10_24h, mid_cat12_24h and mid_cat15_48h.  It is not expanded here.
The imported MTF implementation keeps the state/quantile grid fixed and
selects each exit only from June rolling folds before round6 is inspected.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

import mtf_qlib_state as m  # noqa: E402


OUT = m.HERE / "mtf_exit_grid_results"
OUT.mkdir(parents=True, exist_ok=True)


def run_one(exit_index: int, symbols: list[str]) -> dict[str, Any]:
    m.EXIT_INDEX = int(exit_index)
    m.EXIT_NAME = str(m.q.r.EXIT_CONFIGS[exit_index]["name"])
    name = m.EXIT_NAME
    print(f"=== exit {name} ===", flush=True)
    history_events, history_labels, history_exits = m.fixed_period(m.HIST_EVENTS, m.HIST_CACHE, m.HIST_DATA, symbols)
    forward_events, forward_labels, forward_exits = m.fixed_period(m.FORWARD_EVENTS, m.FORWARD_CACHE, m.FORWARD_DATA, symbols)
    history_start_raw, history_end = m.period_end(history_events)
    forward_start_raw, forward_end = m.period_end(forward_events)
    history_start = history_start_raw + m.WARMUP_15M_BARS * m.TF_STEPS["15m"]
    forward_start = forward_start_raw + m.WARMUP_15M_BARS * m.TF_STEPS["15m"]
    hmask = history_events.signal_time.to_numpy(np.int64) >= history_start
    fmask = forward_events.signal_time.to_numpy(np.int64) >= forward_start
    history_events, history_labels, history_exits = history_events.loc[hmask].reset_index(drop=True), history_labels[hmask], history_exits[hmask]
    forward_events, forward_labels, forward_exits = forward_events.loc[fmask].reset_index(drop=True), forward_labels[fmask], forward_exits[fmask]
    history_start, history_end = m.period_end(history_events)
    forward_start, forward_end = m.period_end(forward_events)
    print(f"{name}: history={len(history_events)} forward={len(forward_events)}", flush=True)

    history_events = m.add_mtf_features(history_events, m.HIST_DATA)
    forward_events = m.add_mtf_features(forward_events, m.FORWARD_DATA)
    history_frame, history_lookup = m.qlib_frame(history_events, history_labels, np.arange(len(history_events), dtype=np.int64))
    forward_frame, forward_lookup = m.qlib_frame(forward_events, forward_labels, np.arange(len(forward_events), dtype=np.int64))

    detail_rows: list[dict[str, Any]] = []
    for fold in m.q.make_folds(history_start, history_end):
        train_end = fold["val_start"] - m.PURGE_MS
        train_scores, val_scores = m.fit_qlib(
            history_events, history_labels, history_frame, history_lookup,
            fold["train_start"], train_end, fold["val_start"], fold["val_end"],
        )
        for mode in m.STATE_MODES:
            for quantile in m.SCORE_QUANTILES:
                try:
                    threshold = m.threshold_for(train_scores, history_events, mode, fold["train_start"], train_end, quantile)
                except RuntimeError:
                    continue
                stats = m.metric(history_events, history_labels, history_exits, val_scores, mode, threshold, fold["val_start"], fold["val_end"])
                detail_rows.append({"exit_name": name, "fold": fold["fold"], "state_mode": mode, "score_quantile": quantile, "score_threshold": threshold, **stats})
        print(f"{name}: completed fold {fold['fold']}", flush=True)
    detail = pd.DataFrame(detail_rows)
    detail.to_csv(OUT / f"{name}_development_folds.csv", index=False)
    summary, selected = m.select_summary(detail)
    summary.insert(0, "exit_name", name)
    summary.to_csv(OUT / f"{name}_development_summary.csv", index=False)
    print(f"{name}: development selected {selected.to_dict()}", flush=True)

    final_train_end = history_end - m.PURGE_MS
    train_scores, forward_scores = m.fit_history_predict_forward(
        history_frame, history_lookup, history_events,
        forward_frame, forward_lookup, forward_events,
        history_start, final_train_end, forward_start, forward_end,
    )
    forward_rows: list[dict[str, Any]] = []
    for mode in m.STATE_MODES:
        for quantile in m.SCORE_QUANTILES:
            try:
                threshold = m.threshold_for(train_scores, history_events, mode, history_start, final_train_end, quantile)
            except RuntimeError:
                continue
            stats = m.metric(forward_events, forward_labels, forward_exits, forward_scores, mode, threshold, forward_start, forward_end)
            forward_rows.append({
                "exit_name": name, "state_mode": mode, "score_quantile": quantile,
                "score_threshold": threshold,
                "selected_on_development": bool(mode == str(selected.state_mode) and quantile == float(selected.score_quantile)),
                **stats,
            })
    forward = pd.DataFrame(forward_rows)
    forward.to_csv(OUT / f"{name}_forward_comparison.csv", index=False)
    selected_forward = forward[forward.selected_on_development].iloc[0].to_dict()
    result = {
        "exit_name": name,
        "exit_index": exit_index,
        "development_selected": selected.to_dict(),
        "forward_selected": selected_forward,
        "target_met": bool(selected_forward["signals_min_day"] >= 50 and selected_forward["win_rate_pct"] >= 70.0 and selected_forward["net_sum_pct"] > 0.0),
        "history_events": len(history_events),
        "forward_events": len(forward_events),
        "timeframes": m.TIMEFRAMES,
        "common_symbols": len(symbols),
        "real_orders_allowed": False,
    }
    (OUT / f"{name}_selection.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(f"{name}: forward selected {selected_forward}", flush=True)
    return result


def main() -> None:
    m.q.qlib_init()
    symbols = m.common_symbols()
    results = [run_one(index, symbols) for index in range(len(m.q.r.EXIT_CONFIGS))]
    table = pd.DataFrame([
        {
            "exit_name": item["exit_name"],
            "development_state": item["development_selected"]["state_mode"],
            "development_quantile": item["development_selected"]["score_quantile"],
            "development_min_net_sum_pct": item["development_selected"]["min_net_sum_pct"],
            "development_min_signals_per_day": item["development_selected"]["min_signals_per_day"],
            "forward_win_rate_pct": item["forward_selected"]["win_rate_pct"],
            "forward_net_sum_pct": item["forward_selected"]["net_sum_pct"],
            "forward_max_drawdown_pct": item["forward_selected"]["max_drawdown_pct"],
            "forward_signals_per_day": item["forward_selected"]["signals_per_day"],
            "forward_signals_min_day": item["forward_selected"]["signals_min_day"],
            "target_met": item["target_met"],
        }
        for item in results
    ])
    table.to_csv(OUT / "exit_grid_summary.csv", index=False)
    (OUT / "exit_grid_selection.json").write_text(json.dumps({"timeframes": m.TIMEFRAMES, "common_symbols": len(symbols), "results": results}, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    report = [
        "# 1m/3m/5m/15m Qlib 多周期退出网格",
        "",
        "退出配置仅使用此前已声明的 mid_cat10_24h、mid_cat12_24h、mid_cat15_48h；每个退出配置分别在 6 月滚动折选择状态和分位，再冻结测试 round6。没有读取 1h/4h。",
        "",
        "汇总见 `exit_grid_summary.csv`；每个退出配置都有独立的 development_folds、development_summary、forward_comparison 和 selection 文件。",
        "",
        "即使某个前向诊断组合表现好，也只有 selected_on_development=true 的组合可以作为严格协议结果，避免用前向结果反选。",
    ]
    (OUT / "MTF_EXIT_GRID_REPORT.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(table.to_string(index=False), flush=True)


if __name__ == "__main__":
    main()
