"""dev 组合评估：原方案（熔断）vs 开仓过滤 vs 补仓规则。阈值取 dev 五分位点（预先按诊断结论选定，不再搜索）。
- F_qv  ：挂单前 60 分钟平均成交额 ÷ 24h 平均 > dev 80% 分位 → 不挂
- F_btc ：BTC 过去 60 分钟 z 值 < dev 20% 分位 → 不挂
- F_ls  ：全市场账户多空比 > dev 80% 分位 → 不挂
- ADD   ：成交分钟收盘后 bounce =（收盘 − 成交价）/ 深度 ≤ dev 40% 分位（≈ +0.05，即收盘没有明显弹起）→ 下一分钟开盘再买同样数量，
          与原单同一止损、止盈、同时平仓。
熔断（3 笔 / 240 分钟）按成交时间在过滤之后执行。组合：每笔风险 0.5% 复利；补仓那一份按原单同名义计入。
"""
import json
import sys

import numpy as np
import pandas as pd

from wf_data import PF

sys.path.insert(0, str(PF))
from pf_sim import breaker, simulate  # noqa: E402

DEV = pd.read_parquet("data/dev_fills.parquet")
Q = {"qv_rel": float(DEV.qv_rel.quantile(.8)), "btc_z60": float(DEV.btc_z60.quantile(.2)), "glob_ls": float(DEV.glob_ls.quantile(.8)),
     "bounce": float(DEV.dropna(subset=["R_add"]).bounce.quantile(.4))}
PERIODS = {"2022-24": ("2022-01-08", "2024-12-31 23:59"), "2025-26": ("2025-01-01", "2026-10-31 23:59")}


def apply(t, filters=(), add=False):
    m = np.ones(len(t), bool)
    if "qv" in filters:
        m &= ~(t.qv_rel > Q["qv_rel"]).to_numpy()
    if "btc" in filters:
        m &= ~(t.btc_z60 < Q["btc_z60"]).to_numpy()
    if "ls" in filters:
        m &= ~(t.glob_ls > Q["glob_ls"]).to_numpy()
    b = breaker(t[m], 3, 240)
    if add:
        a = b[b.R_add.notna() & (b.bounce <= Q["bounce"])].copy()
        a["entry_time"] = a.entry_time + pd.Timedelta(minutes=1); a["net"] = a.R_add * a.stop_pct; a["R"] = a.R_add; a["is_add"] = True
        b = pd.concat([b.assign(is_add=False), a], ignore_index=True)
    return b


def evaluate(t, period, **kw):
    a, z = PERIODS[period]; b = apply(t[t.period == period], **kw)
    s = simulate(b, {"WICK": 0.005}, a, z)
    base = b[~b.get("is_add", pd.Series(False, index=b.index)).astype(bool)]
    return {"base_trades": int(len(base)), "adds": int(len(b) - len(base)), "R_per_entry": round(float(b.R.sum() / max(len(base), 1)), 4),
            "sum_R": round(float(b.R.sum()), 1), "cagr_pct": s["cagr_pct"], "max_dd_pct": s["max_dd_pct"],
            "ret_over_dd": round(s["cagr_pct"] / s["max_dd_pct"], 2) if s["max_dd_pct"] else None}


def main():
    variants = {"原方案（熔断）": {}, "过滤 qv": {"filters": ("qv",)}, "过滤 btc": {"filters": ("btc",)}, "过滤 ls": {"filters": ("ls",)},
                "过滤 qv+btc+ls": {"filters": ("qv", "btc", "ls")}, "补仓": {"add": True},
                "过滤 qv+btc+ls + 补仓": {"filters": ("qv", "btc", "ls"), "add": True}}
    out = {"thresholds": Q, "results": {}}
    print("阈值", {k: round(v, 4) for k, v in Q.items()})
    for name, kw in variants.items():
        out["results"][name] = {p: evaluate(DEV, p, **kw) for p in PERIODS}
        print(f"{name:22s} " + " || ".join(f"{p}: 开仓 {r['base_trades']} 补 {r['adds']} 每笔 {r['R_per_entry']}R 总 {r['sum_R']}R 年化 {r['cagr_pct']}% 回撤 {r['max_dd_pct']}% 比 {r['ret_over_dd']}"
                                           for p, r in out["results"][name].items()))
    json.dump(out, open("data/dev_rules.json", "w"), indent=1, ensure_ascii=False)


if __name__ == "__main__":
    main()
