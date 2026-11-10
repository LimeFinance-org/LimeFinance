"""研究线：EMA 34/60/80/200 均线带 + 固定 3:1 盈亏比（做多 + 做空）。

用户在手机上肉眼看 EMA 34/60/80/200，感觉“有效但滞后”，要求盈亏比 3:1。
与 AI_RESEARCH_HANDOFF.md 中旧 EMA 研究线的区别：
- 不搜索 EMA 参数，只检验用户实际使用的 34/60/80/200；
- 出场固定为 止盈 = 3 × 止损距离（3:1），止损 / 止盈先后在 1 分钟数据上判定，不在大周期 K 线内猜顺序；
- 12 个币，三个周期（15m / 1h / 4h），三种入场方式；
- 单独量化“滞后”：入场时整段波段行情已经走了多少。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
ARTIFACT_DIR = ROOT / "artifacts"
KLINE_DIRS = [ROOT.parent / "strategy_fast_move_ml" / "data", ROOT.parent / "strategy_wick_reversal" / "data"]
FUNDING_DIRS = [ROOT.parent / "strategy_big_move_ml" / "data", ROOT.parent / "strategy_wick_reversal" / "data"]

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT", "ADAUSDT", "AVAXUSDT",
           "LINKUSDT", "LTCUSDT", "DOTUSDT", "TRXUSDT"]
BAR_MS = 60_000

EMAS = (34, 60, 80, 200)
TIMEFRAMES = {"15m": 15, "1h": 60, "4h": 240}
RULES = ["R1_align", "R2_pullback", "R3_early"]
STOPS = ["atr1.5", "atr3", "swing"]          # 止损：1.5×ATR / 3×ATR / 最近 10 根最低点下方（做空对称）
RR = 3.0                                      # 止盈 = 3 × 止损距离
ATR_LEN = 14
SWING_LOOKBACK = 10
SWING_BUFFER_ATR = 0.1
MIN_STOP_ATR, MAX_STOP_ATR = 0.5, 4.0         # swing 止损距离限制在 0.5–4 ATR，超出则不开仓
MAX_HOLD_BARS = 100                           # 最长持仓 100 根（该周期），到期按市价平仓

# 切分：dev 2022–2024（6 个半年折），test 2025-01 → 2026-10（本研究线未查看，冻结后只跑一次）
DEV_START, DEV_END = "2022-02-01", "2024-12-31 23:59"      # 1 月用于 EMA200 预热
TEST_START, TEST_END = "2025-01-01", "2026-10-31 23:59"
DEV_FOLDS = [("2022-02-01", "2022-06-30 23:59"), ("2022-07-01", "2022-12-31 23:59"),
             ("2023-01-01", "2023-06-30 23:59"), ("2023-07-01", "2023-12-31 23:59"),
             ("2024-01-01", "2024-06-30 23:59"), ("2024-07-01", "2024-12-31 23:59")]

# 成本（每边）：进场市价；止损市价 + 滑点；止盈限价
TAKER_FEE, MAKER_FEE = 0.0005, 0.0002
ENTRY_SLIPPAGE, STOP_SLIPPAGE, MKT_SLIPPAGE = 0.0002, 0.0005, 0.0002
TP_THROUGH = 0.0002                           # 止盈限价需被穿过 0.02% 才算成交

# 仓位：每笔亏到止损 = 总资金的 RISK_PER_TRADE；单笔名义上限 MAX_NOTIONAL × 总资金；不复利
RISK_PER_TRADE = 0.005
MAX_NOTIONAL = 1.0

# 选择规则（预先登记）：每个 (规则, 止损, 周期) 的折得分 = 净收益/max(回撤,2%)，配置得分 = 6 折中位数；
# 平滑得分 = 同一 (规则, 止损) 下相邻周期（含自身）的平均；
# 合格 = 每折交易 ≥ 20、≥ 4/6 折净收益为正、合计 > 0、扣成本后平均 R > 0；合格者中取平滑得分最高。
MIN_FOLD_TRADES = 20
MIN_POSITIVE_FOLDS = 4
RANDOM_SEED = 20261110
