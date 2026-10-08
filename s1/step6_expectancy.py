# -*- coding: utf-8 -*-
"""
Step 6: 明细统计——验证 1:1 固定3%止盈止损下的真实胜率与单笔期望。
直接回答"会不会亏、胜率是不是太低"。
对每个币输出：
  笔数 / 胜率 / 平均盈利% / 平均亏损% / 单笔期望% / 盈亏平衡胜率% / 净利%
配置：15m S4(sl3tp3) 与 MTF 5m S4+15mReg(sl3tp3)
"""
import numpy as np
from common import (MAIN_COIN, VAL_COINS, load_kline, add_emas, backtest,
                    save_json, SLIP, FEE)
from strategies import STRATEGIES

E = dict(sl=0.03, tp=0.03, max_bars=None)
COINS = [MAIN_COIN] + VAL_COINS

def detailed(trades):
    if not trades:
        return None
    rets = np.array([t["ret"] for t in trades])
    wins = rets[rets > 0]
    losses = rets[rets <= 0]
    avg_win = wins.mean() * 100 if len(wins) else 0
    avg_loss = losses.mean() * 100 if len(losses) else 0
    exp = rets.mean() * 100
    wr = len(wins) / len(rets) * 100
    # 盈亏平衡胜率（考虑成本）：需要 avg_win*BEP = avg_loss*(1-BEP)
    bep = avg_loss / (avg_win + avg_loss) * 100 if (avg_win + avg_loss) > 0 else 0
    return dict(trades=len(rets), winrate=round(wr, 1),
                avg_win=round(avg_win, 3), avg_loss=round(avg_loss, 3),
                exp=round(exp, 3), bep=round(bep, 1), net=round(rets.sum() * 100, 2))

def run_15m_s4(coin):
    df = add_emas(load_kline(coin, "15m"))
    s4 = STRATEGIES[3]
    t, _ = backtest(df, s4["long_fn"](df), s4["short_fn"](df), **E)
    return detailed(t), t

def run_mtf(coin):
    l = add_emas(load_kline(coin, "5m"))
    h = add_emas(load_kline(coin, "15m"))
    regime = h["close"] > h["ema200"]
    regime_l = regime.reindex(l.index, method="ffill").fillna(False)
    s4 = STRATEGIES[3]
    t, _ = backtest(l, s4["long_fn"](l) & regime_l, s4["short_fn"](l) & ~regime_l, **E)
    return detailed(t), t

def print_table(title, fn):
    print("\n" + "=" * 96)
    print(title)
    print("=" * 96)
    print(f"{'币种':<10}{'笔数':>6}{'胜率%':>8}{'avgWin%':>9}{'avgLoss%':>10}{'期望%':>9}{'BEP%':>8}{'净利%':>9}")
    all_exp, all_wr, all_net = [], [], []
    for c in COINS:
        d, _ = fn(c)
        if not d:
            continue
        print(f"{c:<10}{d['trades']:>6}{d['winrate']:>7.1f}{d['avg_win']:>9.3f}{d['avg_loss']:>10.3f}"
              f"{d['exp']:>9.3f}{d['bep']:>7.1f}{d['net']:>9.2f}")
        all_exp.append(d["exp"]); all_wr.append(d["winrate"]); all_net.append(d["net"])
    print("-" * 96)
    print(f"{'平均':<10}{'':>6}{np.mean(all_wr):>7.1f}{'':>18}"
          f"{np.mean(all_exp):>9.3f}{'':>16}{np.mean(all_net):>9.2f}")
    print(f"  说明: 期望>0 且 平均胜率>盈亏平衡胜率 => 长期为正；净值累计为正 => 这套会赚")

print("配置1：15m S4（close vs EMA200）+ 3%/3% 止盈止损")
print_table("配置1：15m S4 + 3%止盈止损", run_15m_s4)
print_table("配置2：MTF 5m S4 + 15m EMA200 regime 过滤 + 3%/3%", run_mtf)

print("\n[保存] results/step6_expectancy.json")
save_json("step6_expectancy.json", {
    "note": "1:1盈亏比+3%固定止盈止损，需胜率>盈亏平衡胜率(BEP)才盈利",
    "configs": {
        "15m_S4": {c: run_15m_s4(c)[0] for c in COINS},
        "MTF_5m_S4": {c: run_mtf(c)[0] for c in COINS},
    }
})