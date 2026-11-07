"""研究线配置：大涨大跌标注 → 开仓/平仓模型 → 因果回测。

所有可调参数集中在这里。PROTOCOL.md 冻结的就是这里的取值；
看过 OOS 之后再改这里的任何东西，都需要换一段新的、未看过的留出区间。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"            # 原始与整理后的行情（被 .gitignore 排除）
ARTIFACT_DIR = ROOT / "artifacts"   # 模型、冻结选择、报告（提交到仓库）

# ---------------------------------------------------------------- 数据
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
INTERVAL = "1h"
BAR_MS = 3_600_000
DATA_START = "2020-01"   # 含
DATA_END = "2026-10"     # 含（最后一个完整月份）

# ---------------------------------------------------------------- 时间切分（UTC）
# dev  : 2020-01 → 2024-12，只在这里训练、早停和选阈值（滚动前推）
# test : 2025-01 → 2026-10，冻结后只运行一次的样本外区间
DEV_START = "2020-01-01"
DEV_END = "2024-12-31 23:00"
TEST_START = "2025-01-01"
TEST_END = "2026-10-31 23:00"

# 滚动前推折：用 ≤ fit_end 的数据训练（最后 ES_MONTHS 个月做早停），评估下一整年
WALK_FORWARD_FOLDS = [
    {"fit_end": "2021-12-31 23:00", "eval_start": "2022-01-01", "eval_end": "2022-12-31 23:00"},
    {"fit_end": "2022-12-31 23:00", "eval_start": "2023-01-01", "eval_end": "2023-12-31 23:00"},
    {"fit_end": "2023-12-31 23:00", "eval_start": "2024-01-01", "eval_end": "2024-12-31 23:00"},
]
ES_MONTHS = 6
# 最终（用于 test 的）模型：同一流程，fit_end = DEV_END

# ---------------------------------------------------------------- 大涨大跌标注
ATR_LEN = 24                 # 1h × 24 = 1 天
ZIGZAG_ATR_MULT = 6.0        # 反转阈值 = max(ZIGZAG_MIN_PCT, 6 × ATR%)
ZIGZAG_MIN_PCT = 0.03        # 至少 3% 才算一次摆动
BIG_MOVE_MIN_PCT = 0.06      # 摆动段幅度 ≥ 6% 才标为“大涨/大跌”
BIG_MOVE_ATR_MULT = 10.0     # 且幅度 ≥ 10 × 起点 ATR%
ENTRY_ZONE_FRAC = 0.35       # 已走完幅度 ≤ 35% 的 K 线 → 开仓区
EXIT_ZONE_FRAC = 0.80        # 已走完幅度 ≥ 80% 的 K 线 → 平仓区（或已进入反向段）
LABEL_HORIZON = 24 * 14      # 标注最多看未来 14 天（用于 purge）

# ---------------------------------------------------------------- 成本与执行
FEE_PER_SIDE = 0.0005        # 币安 USDT-M taker 0.05%
SLIPPAGE_PER_SIDE = 0.0002   # 每边滑点 0.02%
USE_FUNDING = True           # 持仓跨过资金费结算时计入资金费

# ---------------------------------------------------------------- 回测状态机（结构固定，阈值在 dev 滚动前推折上选）
STOP_ATR_MULT = 3.0          # 初始止损 = 入场价 ∓ 3 × ATR(信号 K 线)
MAX_HOLD_BARS = 24 * 10      # 最长持仓 10 天
COOLDOWN_BARS = 2            # 平仓后冷却 2 根 K 线

# 阈值网格（只在 dev 的滚动前推折上搜索）
ENTRY_THRESHOLDS = [0.200, 0.225, 0.250, 0.275, 0.300, 0.325, 0.350, 0.375, 0.400]
EXIT_THRESHOLDS = [0.50, 0.60, 0.70, 0.80, 0.90, 1.01]  # 1.01 = 关闭模型平仓，只用止损/反手/最长持仓
MIN_FOLD_TRADES = 15         # 每一折至少 15 笔交易
MIN_POSITIVE_FOLDS = 2       # 至少 2/3 折净收益为正

RANDOM_SEED = 20261107
