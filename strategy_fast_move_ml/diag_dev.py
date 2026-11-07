"""dev 诊断（只用 2023–2024 评估折）：亏损来自方向还是成本？入场时急涨急跌已经走了多少？"""
import json

import numpy as np
import pandas as pd

import config as C
from features import feature_columns
from train import backtest, load_all, per_symbol, predict_all, train_models

data = load_all(); feats = feature_columns(data)
out = {}
allt = []
for fd in C.WALK_FORWARD_FOLDS:
    m, _ = train_models(data, feats, fd["fit_end"])
    ev = data[(data.time >= fd["eval_start"]) & (data.time <= fd["eval_end"])]
    sd = per_symbol(ev, predict_all(m, ev, feats))
    for th in (0.10, 0.15, 0.22):
        tr, _ = backtest(sd, th, 0.9, 20.0, fd["eval_start"], fd["eval_end"])
        tr["th"] = th; tr["fold"] = fd["eval_start"]; allt.append(tr)
    del ev, sd
tr = pd.concat(allt, ignore_index=True)

# 入场时所在事件的进度
evs = pd.concat([pd.read_csv(C.DATA_DIR / f"fast_moves_{s}.csv", parse_dates=["start_time", "end_time"]).assign(symbol=s)
                 for s in C.SYMBOLS])
k = {s: pd.read_parquet(C.DATA_DIR / f"{s}_1m.parquet", columns=["open_time", "close"]) for s in C.SYMBOLS}
def progress(row):
    e = evs[(evs.symbol == row.symbol) & (evs.start_time <= row.entry_time) & (evs.end_time > row.entry_time)]
    if e.empty:
        return np.nan, False
    e = e.iloc[0]
    p = (row.entry_price - e.start_price) / (e.end_price - e.start_price)
    same = (e.direction == "up") == (row.side == 1)
    return p, same
res = {}
for th, g in tr.groupby("th"):
    pr = g.apply(progress, axis=1, result_type="expand"); g = g.assign(prog=pr[0], same=pr[1])
    inside = g.prog.notna()
    res[str(th)] = {
        "trades": int(len(g)),
        "gross_mean_pct": round(g.gross.mean() * 100, 4), "cost_mean_pct": round(g.cost.mean() * 100, 4),
        "net_mean_pct": round(g.net.mean() * 100, 4),
        "gross_win_rate": round(float((g.gross > 0).mean()), 3),
        "median_hold_min": float(g.bars.median()),
        "share_inside_fast_move": round(float(inside.mean()), 3),
        "inside_same_direction": round(float(g[inside].same.mean()), 3),
        "inside_same_dir_median_progress_at_entry": round(float(g[inside & g.same].prog.median()), 3),
        "gross_mean_pct_inside_same": round(float(g[inside & g.same].gross.mean() * 100), 3),
        "gross_mean_pct_outside": round(float(g[~inside].gross.mean() * 100), 3),
        "share_trades_outside_events": round(float((~inside).mean()), 3),
    }
print(json.dumps(res, indent=1, ensure_ascii=False))
(C.ARTIFACT_DIR / "dev_diagnosis.json").write_text(json.dumps(res, indent=1, ensure_ascii=False))
