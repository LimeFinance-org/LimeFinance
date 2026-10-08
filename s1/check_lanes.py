# -*- coding: utf-8 -*-
"""检查 TUTUSDT 贪心分层用了多少泳道，是否溢出标注区。"""
import numpy as np
from common import load_kline, add_emas, backtest

TF="15m"; SL=0.06; TP=0.03
sym="TUTUSDT"
df = add_emas(load_kline(sym, TF))
c=df["close"]; e200=df["ema200"]
trades,_=backtest(df, c>e200, c<e200, sl=SL, tp=TP)
n=len(df); FIGW=90.0

# 模拟宽度(近似, 用字符数)
def est_width(text):
    return len(text)*5.5  # px近似

def greedy(lab):
    lab.sort(key=lambda r:r[0])
    lanes=[]
    for xbar,text in lab:
        half=(est_width(text)/ (150)) * (n/(FIGW*0.94)) /2  # 近似bar
        left=xbar-half-4
        li=next((k for k,re in enumerate(lanes) if left>=re),len(lanes))
        if li==len(lanes): lanes.append(xbar+half)
        else: lanes[li]=xbar+half
    return lanes

top=[];
bot=[]
for t in trades:
    if t["side"]=="L":
        top.append((t["ei"],"开多 %.6g"%t['entry']))
        top.append((t["xi"],"平多 %.6g"%t['exit']))
    else:
        bot.append((t["ei"],"开空 %.6g"%t['entry']))
        bot.append((t["xi"],"平空 %.6g"%t['exit']))

print("多单标签数:",len(top),"空单标签数:",len(bot))
print("多单泳道数:",len(greedy(top))," 空单泳道数:",len(greedy(bot)))
print("标注区最多可容纳泳道(zone0.28span/lane0.045span):", int(0.28/0.045))