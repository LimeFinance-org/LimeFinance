"""插针策略继续优化：在已用过的 50 个币上选参数（dev），最终在 36 个从未用过的币上一次性检验（opt_holdout.py）。

修正：真正的“只做多”——只挂买单（此前的回测同时挂了卖单再删掉空单，空单会占用持仓位置与冷却时间）。
基准（原配置）用同一修正后的内核重新计算。

网格（预先写死）
- 回测维度：针深 k ∈ {20,24,28}σ；止盈 r ∈ {0.6,0.8,1.0}×针深；止损 s ∈ {0.75,1.0,1.5}×针深；最长持仓 H ∈ {60,120,240} 分钟；
  趋势过滤 ∈ {none, not_bear4h（最近一根已收盘 4h 均线带为空头排列 EMA34<60<80<200 时不挂单）}
- 事后维度（只用当时已知信息）：熔断 (K,W) ∈ {(3,240),(2,240),(3,60)}；
  流动性 ∈ {0, 2 万, 5 万}：挂单前 60 分钟平均每分钟成交额（USDT）低于阈值则不挂
dev 数据：原 12 币 2022-03 → 2026-10；14 个新币与第 3 步 24 个币 2025-01 → 2026-10（熔断在全部 dev 币之间执行）。
折：半年（2022H1 … 2026H2，共 10 折）。
选择（预先登记）：合格 = 交易 ≥ 500、平均 R ≥ 0.05、≥ 7/10 折 R 合计为正；
得分 = 全部交易 R 曲线的 总 R ÷ 最大回撤（R）；平滑得分 = 该配置与 k/r/s/H 各相差一档的相邻配置得分平均；
合格者中取平滑得分最高者。
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import sys

import numpy as np
import pandas as pd

import pf_trades as P
from pf_sim import breaker

sys.path.insert(0, str(P.LF / "strategy_ema_ribbon"))
import ema_data as ED  # noqa: E402
from labeling import njit, sigma_pct  # noqa: E402
from wick_backtest import _frame, _masks  # noqa: E402

KS, RS, SS, HS = [20.0, 24.0, 28.0], [0.6, 0.8, 1.0], [0.75, 1.0, 1.5], [60, 120, 240]
TRENDS = ["none", "not_bear4h"]
BREAKERS = [(3, 240), (2, 240), (3, 60)]
LIQS = [0.0, 20_000.0, 50_000.0]
BASE = {"k": 24.0, "r": 0.8, "s": 1.0, "H": 120, "trend": "none", "K": 3, "W": 240, "liq": 0.0}
FOLDS = [f"{y}{h}" for y in range(2022, 2027) for h in ("H1", "H2")]


@njit(cache=True)
def kernel_long(o, h, l, c, sig, nxt_ok, ok, k, r, s, horizon, cooldown, through):
    n = len(o); cap = n // 2 + 2
    side_a = np.empty(cap, np.int64); ent_a = np.empty(cap, np.int64); ex_a = np.empty(cap, np.int64)
    epx = np.empty(cap); xpx = np.empty(cap); rs = np.empty(cap, np.int64); dep = np.empty(cap); m = 0
    pos = 0; entry = 0.0; stop = 0.0; tgt = 0.0; i_ent = 0; cool = -1; depth = 0.0
    for i in range(1, n):
        if pos != 0:
            done = False
            if o[i] <= stop:
                xpx[m] = o[i]; rs[m] = 1; done = True
            elif l[i] <= stop:
                xpx[m] = stop; rs[m] = 0; done = True
            elif h[i] >= tgt * (1 + through):
                xpx[m] = tgt; rs[m] = 2; done = True
            if done:
                side_a[m] = 1; ent_a[m] = i_ent; ex_a[m] = i; epx[m] = entry; dep[m] = depth; m += 1
                pos = 0; cool = i + cooldown
        elif ok[i - 1] and nxt_ok[i - 1] and i - 1 >= cool:
            depth = k * sig[i - 1] * c[i - 1]
            lb = c[i - 1] - depth
            if l[i] <= lb * (1 - through):
                pos = 1; entry = min(lb, o[i]); stop = entry - s * depth; tgt = entry + r * depth; i_ent = i
                if l[i] <= stop:
                    side_a[m] = 1; ent_a[m] = i; ex_a[m] = i; epx[m] = entry; xpx[m] = stop; rs[m] = 5; dep[m] = depth; m += 1
                    pos = 0; cool = i + cooldown
        last = (i == n - 1) or (not nxt_ok[i])
        if pos != 0 and last:
            side_a[m] = 1; ent_a[m] = i_ent; ex_a[m] = i; epx[m] = entry; xpx[m] = c[i]; rs[m] = 4; dep[m] = depth; m += 1
            pos = 0; cool = i + cooldown
        elif pos != 0 and i - i_ent + 1 >= horizon:
            side_a[m] = 1; ent_a[m] = i_ent; ex_a[m] = i + 1; epx[m] = entry; xpx[m] = o[i + 1]; rs[m] = 3; dep[m] = depth; m += 1
            pos = 0; cool = i + 1 + cooldown
    return side_a[:m], ent_a[:m], ex_a[:m], epx[:m], xpx[:m], rs[:m], dep[:m]


def load(sym: str, universe: str) -> tuple[pd.DataFrame, pd.DataFrame | None]:
    """返回带 σ、连续性、有效性、前 60 分钟平均成交额、4h 空头排列标记的 1m K 线。"""
    if universe == "orig12":
        df = pd.read_parquet(ED.kline_path(sym), columns=["open_time", "open", "high", "low", "close", "volume", "quote_volume"])
        fund = P.WD.funding(sym)
    else:
        d = {"new14": P.LF / "strategy_ema_ribbon" / "data" / "hold_coin", "nb24": P.ROOT / "newbatch" / "data",
             "holdout2": P.ROOT / "holdout2" / "data"}[universe]
        df = pd.read_parquet(d / f"{sym}_1m.parquet", columns=["open_time", "open", "high", "low", "close", "volume", "quote_volume"])
        fp = d / f"{sym}_funding.csv"
        fund = None
        if fp.exists():
            fund = pd.read_csv(fp).dropna(); fund["time"] = fund["time"].astype("int64"); fund = fund.sort_values("time").reset_index(drop=True)
    df = df.reset_index(drop=True)
    df["time"] = pd.to_datetime(df.open_time, unit="ms"); df["symbol"] = sym
    df["contig"] = df.open_time.diff().fillna(60_000).eq(60_000)
    df["sigma_pct"] = sigma_pct(df).astype(np.float64)
    df["valid_feat"] = np.arange(len(df)) >= 10080
    df["qv60"] = df.quote_volume.rolling(60, min_periods=60).mean()          # 截至该分钟收盘（含）的前 60 分钟
    m1 = df[["open_time", "open", "high", "low", "close", "volume"]].copy()
    m1["contig"] = df["contig"]
    b = ED.indicators(ED.resample(m1, 240))
    bear = ((b.e34 < b.e60) & (b.e60 < b.e80) & (b.e80 < b.e200) & b.valid).to_numpy()
    q = pd.merge_asof(pd.DataFrame({"t": df.open_time + 60_000}),
                      pd.DataFrame({"t": b.open_time + 240 * 60_000, "bear": bear}).sort_values("t"), on="t", direction="backward")
    df["bear4h"] = q["bear"].fillna(False).astype(bool).to_numpy()            # 截至该分钟收盘时最近一根已收盘 4h
    return df, fund


def run_cfg(df, fund, k, r, s, H, trend, start, end, through=None):
    import wick_config as WC
    th = WC.TRADE_THROUGH if through is None else through
    in_rng, nxt_ok = _masks(df, start, end)
    ok = df["valid_feat"].to_numpy() & in_rng
    if trend == "not_bear4h":
        ok = ok & ~df["bear4h"].to_numpy()
    side, ient, iex, epx, xpx, rs, dep = kernel_long(df.open.to_numpy(), df.high.to_numpy(), df.low.to_numpy(), df.close.to_numpy(),
                                                     df.sigma_pct.to_numpy(), nxt_ok, ok, k, r, s, H, WC.COOLDOWN_BARS, th)
    tr = _frame(df, side, ient, iex, epx, xpx, rs, WC.MAKER_FEE, fund)
    if not len(tr):
        return tr
    tr["stop_pct"] = s * dep / epx
    tr["R"] = tr.net / tr.stop_pct
    tr["qv60"] = df.qv60.to_numpy()[ient - 1]                                   # 挂单时（前一分钟收盘）已知
    tr["strategy"] = "WICK"
    return tr[["symbol", "entry_time", "exit_time", "net", "stop_pct", "R", "reason", "qv60", "strategy"]]


def post(tr, K, W, liq):
    t = tr[(tr.qv60.fillna(0) >= liq)] if liq > 0 else tr
    return breaker(t, K, W) if len(t) else t


def r_curve_score(t):
    t = t.sort_values("exit_time"); R = t.R.to_numpy()
    eq = np.concatenate([[0], np.cumsum(R)]); dd = float(np.max(np.maximum.accumulate(eq) - eq))
    return float(R.sum() / max(dd, 1.0)), dd


def fold_of(ts):
    return ts.dt.year.astype(str) + np.where(ts.dt.month <= 6, "H1", "H2")


def dev_universe():
    sel = json.loads((P.ROOT / "newbatch" / "selected.json").read_text())["selected"]
    return [(s, "orig12", "2022-03-13", "2026-10-31 23:59") for s in P.ORIG] + \
           [(s, "new14", "2025-01-01", "2026-10-31 23:59") for s in P.NEW] + \
           [(s, "nb24", "2025-01-01", "2026-10-31 23:59") for s in sel]


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--freeze", action="store_true"); a = ap.parse_args()
    out_dir = P.ROOT / "opt"; out_dir.mkdir(exist_ok=True)
    runs = list(itertools.product(KS, RS, SS, HS, TRENDS))
    allt = {}
    for sym, uni, st, en in dev_universe():
        df, fund = load(sym, uni)
        for key in runs:
            tr = run_cfg(df, fund, *key, st, en)
            if len(tr):
                allt.setdefault(key, []).append(tr)
        print(sym, uni, "done", flush=True)
    allt = {k: pd.concat(v, ignore_index=True) for k, v in allt.items()}
    rows = {}
    for key, tr in allt.items():
        for (K, W), liq in itertools.product(BREAKERS, LIQS):
            t = post(tr, K, W, liq)
            if not len(t):
                continue
            f = t.groupby(fold_of(t.entry_time)).R.sum()
            sc, dd = r_curve_score(t)
            rows[key + (K, W, liq)] = {
                "k": key[0], "r": key[1], "s": key[2], "H": key[3], "trend": key[4], "K": K, "W": W, "liq": liq,
                "trades": int(len(t)), "avg_R": round(float(t.R.mean()), 4), "sum_R": round(float(t.R.sum()), 1),
                "avg_net_pct": round(float(t.net.mean() * 100), 3), "win_rate": round(float((t.net > 0).mean()), 3),
                "maxdd_R": round(dd, 1), "score": round(sc, 3),
                "fold_sum_R": {k2: round(float(f.get(k2, 0.0)), 1) for k2 in FOLDS},
                "pos_folds": int(sum(f.get(k2, 0.0) > 0 for k2 in FOLDS)),
                "eligible": bool(len(t) >= 500 and t.R.mean() >= 0.05 and sum(f.get(k2, 0.0) > 0 for k2 in FOLDS) >= 7)}
    dims = {"k": KS, "r": RS, "s": SS, "H": HS}
    for kk, row in rows.items():
        nb = [row["score"]]
        for j, (d, vals) in enumerate(dims.items()):
            i = vals.index(kk[j])
            for di in (-1, 1):
                if 0 <= i + di < len(vals):
                    k2 = list(kk); k2[j] = vals[i + di]; k2 = tuple(k2)
                    if k2 in rows:
                        nb.append(rows[k2]["score"])
        row["smoothed_score"] = round(float(np.mean(nb)), 3)
    ranked = sorted(rows.values(), key=lambda r: -r["smoothed_score"])
    best = next((r for r in ranked if r["eligible"]), None)
    base = rows[(BASE["k"], BASE["r"], BASE["s"], BASE["H"], BASE["trend"], BASE["K"], BASE["W"], BASE["liq"])]
    base_rank = next(i for i, r in enumerate(ranked) if r is base) + 1
    (out_dir / "dev_grid.json").write_text(json.dumps(ranked, indent=1, ensure_ascii=False))
    print("configs", len(ranked), "| eligible", sum(r["eligible"] for r in ranked))
    print("BASELINE rank", base_rank, {q: base[q] for q in ("trades", "avg_R", "sum_R", "maxdd_R", "score", "smoothed_score", "pos_folds", "eligible")})
    print("k r s H trend K W liq | trades avgR sumR ddR win | posFolds score smooth elig")
    for r_ in ranked[:15]:
        print(r_["k"], r_["r"], r_["s"], r_["H"], r_["trend"], r_["K"], r_["W"], int(r_["liq"]), "|", r_["trades"], r_["avg_R"], r_["sum_R"],
              r_["maxdd_R"], r_["win_rate"], "|", r_["pos_folds"], r_["score"], r_["smoothed_score"], r_["eligible"])
    for d in ("k", "r", "s", "H", "trend", "K", "W", "liq"):
        print("mean smoothed score by", d, {v: round(float(np.mean([x["smoothed_score"] for x in ranked if x[d] == v])), 3)
                                            for v in dict.fromkeys(x[d] for x in ranked)})
    print("SELECTED", {q: best[q] for q in ("k", "r", "s", "H", "trend", "K", "W", "liq")} if best else None)
    if a.freeze and best:
        sel2 = json.loads((P.ROOT / "holdout2" / "selected.json").read_text())
        code = ["pf_trades.py", "pf_sim.py", "opt_dev.py", "opt_holdout.py"]
        (out_dir / "frozen.json").write_text(json.dumps({
            "selected": {q: best[q] for q in ("k", "r", "s", "H", "trend", "K", "W", "liq")}, "baseline": BASE,
            "dev_selected_row": best, "dev_baseline_row": base, "dev_baseline_rank": base_rank,
            "holdout_symbols": sel2["selected"], "holdout_sha256": sel2["sha256"],
            "code_sha256": {c: sha(P.ROOT / c) for c in code}}, indent=2, ensure_ascii=False))
        print("frozen")


if __name__ == "__main__":
    main()
