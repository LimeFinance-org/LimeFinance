"""研究线：分钟级急涨急跌（十几分钟到几小时内走完的大行情）的开仓/平仓模型，可做多做空。

与 strategy_big_move_ml（1h 波段，行情中位时长约 5 天）是不同的问题：这里只关心 ≤ 6 小时内完成的大幅单边行情。
所有参数集中在这里；PROTOCOL.md 冻结的就是这些取值。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
ARTIFACT_DIR = ROOT / "artifacts"
FUNDING_DIR = ROOT.parent / "strategy_big_move_ml" / "data"   # 复用已下载并校验过的资金费率

# ---------------------------------------------------------------- 数据
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
INTERVAL = "1m"
BAR_MS = 60_000
DATA_START = "2022-01"
DATA_END = "2026-10"

# ---------------------------------------------------------------- 切分（UTC）
DEV_START = "2022-01-01"
DEV_END = "2024-12-31 23:59"
TEST_START = "2025-01-01"
TEST_END = "2026-10-31 23:59"
# 半年滚动前推折：用 ≤ fit_end 的数据训练（最后 ES_MONTHS 个月早停），评估接下来半年
WALK_FORWARD_FOLDS = [
    {"fit_end": "2022-12-31 23:59", "eval_start": "2023-01-01", "eval_end": "2023-06-30 23:59"},
    {"fit_end": "2023-06-30 23:59", "eval_start": "2023-07-01", "eval_end": "2023-12-31 23:59"},
    {"fit_end": "2023-12-31 23:59", "eval_start": "2024-01-01", "eval_end": "2024-06-30 23:59"},
    {"fit_end": "2024-06-30 23:59", "eval_start": "2024-07-01", "eval_end": "2024-12-31 23:59"},
]
ES_MONTHS = 3

# ---------------------------------------------------------------- 急涨急跌标注（1m）
VOL_LEN = 1440               # σ = 1 分钟 ATR%（按 1 天平滑）
REV_SIGMA = 12.0             # ZigZag 反转阈值 = max(REV_MIN_PCT, 12σ)
REV_MIN_PCT = 0.006
BIG_SIGMA = 30.0             # 急涨/急跌：幅度 ≥ max(BIG_MIN_PCT, 30σ)
BIG_MIN_PCT = 0.015
MAX_DURATION_MIN = 360       # 且在 6 小时内走完
ENTRY_ZONE_FRAC = 0.35
EXIT_ZONE_FRAC = 0.80

# ---------------------------------------------------------------- 训练采样
NEG_SAMPLE = 0.08            # 开仓模型：观望样本抽 8%（按 1/0.08 加权，保持概率校准）
EXIT_SAMPLE = 0.10           # 平仓模型：均匀抽 10%

# ---------------------------------------------------------------- 成本与执行
FEE_PER_SIDE = 0.0005
SLIPPAGE_PER_SIDE = 0.0002   # 另报告 0.0005 的敏感性
USE_FUNDING = True
MAX_HOLD_BARS = 360          # 最长持仓 6 小时
COOLDOWN_BARS = 5

# ---------------------------------------------------------------- 选择网格（只在 dev 折上）
ENTRY_THRESHOLDS = [0.06, 0.08, 0.10, 0.12, 0.15, 0.18, 0.22]
# 开发记录：首次运行用 0.20–0.45，但 dev 各折 P(多/空) 的 99.9 分位只有 0.13–0.27，
# 阈值 ≥0.3 时每半年仅 2–48 笔，网格不覆盖模型的实际输出范围，因此改为本网格重跑（仍只用 dev）。
EXIT_THRESHOLDS = [0.60, 0.75, 0.90]
STOP_SIGMA = [10.0, 20.0]    # 初始止损 = 入场价 ∓ k·σ
MIN_FOLD_TRADES = 30
MIN_POSITIVE_FOLDS = 3       # 4 折中至少 3 折净收益为正
# 选择得分 = 相邻入场阈值（含自身）的“各折 收益/max(回撤,2%) 中位数”的平均——惩罚孤立尖峰

RANDOM_SEED = 20261107
