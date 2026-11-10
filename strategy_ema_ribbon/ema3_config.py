"""v3：滚动优化（walk-forward）——只用历史数据、不泄露未来。

每半年（1/1、7/1）用“决策日之前”的数据在候选配置里选出表现最好的一个，交易下一个半年；
过去没有任何配置赚钱时，下一个半年空仓。所有交易都按半年区块独立回测、区块结束强制平仓，
因此训练窗口里的每一笔交易都在决策日之前已经平仓。

说明：候选配置（v2 的 108 个）是在看过部分历史结果之后设计的，这一层无法完全消除，报告中注明。
"""
from ema2_config import *  # noqa: F401,F403

ARTIFACT_DIR_V3 = ARTIFACT_DIR / "v3"  # noqa: F405

TRADE_START = "2020-07-01"                       # 最早可产生交易的时间（4h 指标与日线 EMA200 预热完成后）
BLOCK_STARTS = [f"{y}-{m:02d}-01" for y in range(2020, 2027) for m in (1, 7) if f"{y}-{m:02d}-01" >= TRADE_START]
LAST_END = "2026-10-31 23:59"

# 训练窗口（月）：主方案 12 个月；24 个月与扩展窗口仅作敏感性报告
WINDOWS = {"12m": 12, "24m": 24, "expanding": None}
PRIMARY_WINDOW = "12m"
# 方向选项：主方案多空都做（108 个候选）；“允许只做多 / 只做空”（324 个候选）仅作敏感性报告
SIDE_SETS = {"both": ["both"], "with_side": ["both", "long", "short"]}
PRIMARY_SIDES = "both"

# 选择规则（预先登记）：训练窗口内交易数 ≥ MIN_TRAIN_TRADES 且平均 R > 0 的候选中，
# 取 组合净收益 / max(最大回撤, 2%) 最高者；没有满足条件的候选 → 下个半年空仓。
MIN_TRAIN_TRADES = 30

# 验收门槛（主方案，2021-07 → 2026-10 拼接的样本外结果）
WF_GATES = {"min_avg_R": 0.05, "min_pf": 1.15, "max_dd_pct": 30.0, "min_share_nonneg_periods": 0.6}
# 另外：把每期选出的配置原样用于 14 个新币（2025-01 → 2026-10），要求平均 R > 0（选择从未看过这些币）
