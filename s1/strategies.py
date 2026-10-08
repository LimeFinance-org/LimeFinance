# -*- coding: utf-8 -*-
"""
EMA 组合策略定义。
每个策略为 {name, long_fn, short_fn, desc}，传入已含 ema 列的 DataFrame，返回布尔 Series。

设计原则（防过拟合）：
- 组合基于 EMA 之间的关系（排列/交叉/价格相对 EMA 位置/斜率方向），
  不针对 TUTUSDT 单独调参，各 EMA 周期固定为 34/60/80/200。
- 信号为"趋势状态"而非精准点位，天然稳健、可跨币迁移。
"""
import numpy as np
import pandas as pd


def _conds(d):
    """基础布尔条件。"""
    e34, e60, e80, e200 = d["ema34"], d["ema60"], d["ema80"], d["ema200"]
    c = d["close"]
    return dict(
        a_all_bull = (e34 > e60) & (e60 > e80) & (e80 > e200),   # 完美多头排列
        a_all_bear = (e34 < e60) & (e60 < e80) & (e80 < e200),   # 完美空头排列
        a_3_bull   = (e34 > e60) & (e60 > e80),                  # 前三条多头
        a_3_bear   = (e34 < e60) & (e60 < e80),
        a_2_bull   = e34 > e60,                                  # 34 > 60
        a_2_bear   = e34 < e60,
        p_abv200   = c > e200,
        p_blw200   = c < e200,
        p_abv80    = c > e80,
        p_blw80    = c < e80,
        p_abv34    = c > e34,
        p_blw34    = c < e34,
        cr34_60_up = (e34 > e60) & (e34.shift(1) <= e60.shift(1)),  # 金叉
        cr34_60_dn = (e34 < e60) & (e34.shift(1) >= e60.shift(1)),  # 死叉
        cr34_200_up= (e34 > e200) & (e34.shift(1) <= e200.shift(1)),
        cr34_200_dn= (e34 < e200) & (e34.shift(1) >= e200.shift(1)),
        sl34_up    = e34 > e34.shift(5),                         # EMA34 上行
        sl34_dn    = e34 < e34.shift(5),
        sl_all_up  = (e34 > e34.shift(5)) & (e60 > e60.shift(5)) & (e80 > e80.shift(5)) & (e200 > e200.shift(5)),
        sl_all_dn  = (e34 < e34.shift(5)) & (e60 < e60.shift(5)) & (e80 < e80.shift(5)) & (e200 < e200.shift(5)),
    )


def _make(name, long_expr, short_expr, desc):
    """根据表达式构造策略。表达式为逻辑公式，用字母指代 _conds 中的键。"""
    def build(expr):
        def fn(d):
            cc = _conds(d)
            # 将表达式中的变量替换为实际 Series
            return _eval(expr, cc)
        return fn
    return {
        "name": name,
        "long_fn": build(long_expr),
        "short_fn": build(short_expr),
        "desc": desc,
    }


def _eval(expr, cc):
    """把逻辑表达式（如 'a_all_bull & p_abv200'）解析为布尔 Series。"""
    # 简单安全的解析：仅支持 and/or/not/括号/变量
    import operator, re
    tokens = re.findall(r"[a-z0-9_]+|\(|\)|\&|\||~", expr)
    # 转成 python 表达式
    py = []
    for t in tokens:
        if t in cc:
            py.append(f"cc[{t!r}]")
        elif t == "&":
            py.append("&")
        elif t == "|":
            py.append("|")
        elif t == "~":
            py.append("~")
        else:
            py.append(t)
    return eval(" ".join(py), {"cc": cc})


# ---------------------------------------------------------------------------
# 策略族定义
# ---------------------------------------------------------------------------
STRATEGIES = [
    _make("S1_full_alignment",
          "a_all_bull", "a_all_bear",
          "完美多头/空头排列：EMA34>EMA60>EMA80>EMA200"),
    _make("S2_align3_abv200",
          "a_3_bull & p_abv200", "a_3_bear & p_blw200",
          "前三条多头 且 价格在EMA200上方"),
    _make("S3_align2_abv200",
          "a_2_bull & p_abv200", "a_2_bear & p_blw200",
          "EMA34>EMA60 且 价格在EMA200上方"),
    _make("S4_price_abv200",
          "p_abv200", "p_blw200",
          "价格相对EMA200位置（趋势方向基准）"),
    _make("S5_golden_cross_34_200",
          "cr34_200_up", "cr34_200_dn",
          "EMA34 上/下穿 EMA200（大级别趋势转折）"),
    _make("S6_golden_cross_34_60",
          "cr34_60_up", "cr34_60_dn",
          "EMA34 上/下穿 EMA60（中级别趋势转折）"),
    _make("S7_align2_abv80",
          "a_2_bull & p_abv80", "a_2_bear & p_blw80",
          "EMA34>EMA60 且 价格在EMA80上方"),
    _make("S8_abv200_align2_sl34",
          "a_2_bull & p_abv200 & sl34_up", "a_2_bear & p_blw200 & sl34_dn",
          "价格>EMA200 + EMA34>EMA60 + EMA34上行"),
    _make("S9_all_rising_alignment",
          "a_all_bull & sl_all_up", "a_all_bear & sl_all_dn",
          "完美排列 且 全部EMA上行"),
    _make("S10_abv200_abv34slope",
          "p_abv200 & p_abv34 & sl34_up", "p_blw200 & p_blw34 & sl34_dn",
          "价格>EMA200 + 价格>EMA34 + EMA34上行"),
]