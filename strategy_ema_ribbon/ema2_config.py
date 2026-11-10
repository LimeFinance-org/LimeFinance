"""v2：在 3:1 固定盈亏比下，让 EMA 34/60/80/200 均线带扣成本后稳定盈利。

只在 dev（2022-02 → 2024-12，原 12 个币）上优化；最终用两组从未查看的数据各检验一次：
- 时间留出：原 12 个币 2020-07 → 2021-12；
- 币种留出：14 个新币（有缺月的整体排除）2025-01 → 2026-10。
2025-01 → 2026-10 的原 12 个币已在 v1 看过，v2 不使用它做任何选择。
"""
from ema_config import *  # noqa: F401,F403

ARTIFACT_DIR_V2 = ARTIFACT_DIR / "v2"  # noqa: F405

TIMEFRAMES_V2 = {"1h": 60, "4h": 240}
ENTRIES = ["M_align", "M_pull", "L_ema34"]     # 市价·排列成形 / 市价·回踩收回 / 在 EMA34 挂限价单（maker）
STOPS_V2 = ["atr2", "atr3", "ema80"]           # ema80：止损 = EMA80 ∓ 0.5×ATR，距离限制在 1–5 ATR
HTF = ["none", "d1_200", "d1_stack"]           # 日线过滤：无 / 日线收盘在日线 EMA200 同侧 / 日线四线同向排列
BREAKEVEN = [0.0, 1.5]                         # 浮盈达到 1.5R 后止损移到开仓价（0 = 不移）
RR = 3.0                                       # 止盈 = 3 × 止损距离（固定）
MAX_HOLD_BARS_V2 = 200
EMA80_BUFFER_ATR = 0.5
STRUCT_MIN_ATR, STRUCT_MAX_ATR = 1.0, 5.0

# dev 合格条件与选择（预先登记）
MIN_FOLD_TRADES_V2 = 15
MIN_POSITIVE_FOLDS_V2 = 4
MIN_AVG_R = 0.05
# 得分 = 6 折 净收益/max(回撤,2%) 的中位数；合格者按得分排序，
# 依次检查“只改一个维度的相邻配置”平均 R 的中位数 > 0（排除孤立尖峰），第一个满足的即为选中配置。

# 最终检验门槛（两组留出数据都要满足）
HOLD_GATES = {"min_trades": 100, "min_avg_R": 0.05, "min_pf": 1.15, "max_dd_pct": 30.0,
              "min_coin_share_positive": 0.6, "min_R_minus_mirror": 0.10}
HOLD_TIME = ("2020-07-01", "2021-12-31 23:59")
HOLD_COIN = ("2025-01-01", "2026-10-31 23:59")
