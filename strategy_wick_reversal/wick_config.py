"""研究线：插针反转——提前挂限价单接住急跌/急涨的极值，博反弹/回落（做多 + 做空）。

与 strategy_fast_move_ml（顺势追急涨急跌）方向相反；与旧“顶底反转”研究的区别：
1 分钟级、限价单在针尖成交（不是收盘后市价追）、每笔硬止损、保守的同根 K 线假设、
验收看净收益 / 回撤 / 最差单日而不是胜率。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
ARTIFACT_DIR = ROOT / "artifacts"
FAST_DIR = ROOT.parent / "strategy_fast_move_ml"            # 复用 1m 数据与特征代码
BIG_DIR = ROOT.parent / "strategy_big_move_ml"              # 复用资金费率

BASE_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]  # 数据在 FAST_DIR/data
EXTRA_SYMBOLS = ["XRPUSDT", "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "LTCUSDT", "DOTUSDT", "TRXUSDT"]
SYMBOLS = BASE_SYMBOLS + EXTRA_SYMBOLS
# 说明：这 12 个都是 2022 年之前已上线、至今仍在交易的主流永续；按“今天还在”选币有幸存者偏差。
DATA_START, DATA_END = "2022-01", "2026-10"
BAR_MS = 60_000

DEV_START, DEV_END = "2022-01-08", "2024-12-31 23:59"       # 前 7 天为特征预热
TEST_START, TEST_END = "2025-01-01", "2026-10-31 23:59"     # 本研究线未看过；dev 通过后只跑一次
DEV_FOLDS = [("2022-01-08", "2022-06-30 23:59"), ("2022-07-01", "2022-12-31 23:59"),
             ("2023-01-01", "2023-06-30 23:59"), ("2023-07-01", "2023-12-31 23:59"),
             ("2024-01-01", "2024-06-30 23:59"), ("2024-07-01", "2024-12-31 23:59")]

# ---------------------------------------------------------------- 成本（每边，占名义）
MAKER_FEE = 0.0002           # 限价单成交（入场、止盈）
TAKER_FEE = 0.0005           # 市价单（止损、超时、强平）
STOP_SLIPPAGE = 0.0005       # 止损滑点（急行情中偏大）
MKT_SLIPPAGE = 0.0002        # 超时 / 强制平仓滑点
TRADE_THROUGH = 0.0002       # 限价单必须被价格穿过 0.02% 才算成交（刚好触及不算，偏保守）

# ---------------------------------------------------------------- 规则网格（只在 dev 上）
# 每分钟在 收盘价 ×(1 ∓ k·σ) 挂买 / 卖限价单，只对下一根 1m K 线有效；σ = 1 分钟 ATR%（1 天平滑）
DEPTH_K = [8.0, 12.0, 16.0, 24.0, 32.0]      # 针的深度（σ 倍数）
TP_FRAC = [0.3, 0.5, 0.8]                    # 止盈 = 成交价 + r × 针深（向挂单前价格回归的比例）
STOP_FRAC = [0.5, 1.0]                       # 止损 = 成交价 − s × 针深
MAX_HOLD = [30, 120]                         # 最长持仓分钟
COOLDOWN_BARS = 5
MIN_FOLD_TRADES = 50
MIN_POSITIVE_FOLDS = 5                       # 6 个半年折中至少 5 折净收益为正
RANDOM_SEED = 20261110
