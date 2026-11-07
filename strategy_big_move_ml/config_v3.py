"""v3：入场过滤——震荡行情不开新仓（平仓逻辑、仓位、止损与 v1 相同）。

v1 / v2 文件不变。2025-01 → 2026-10 已被看过：v3 只在 dev 滚动前推折上选择，
在该区间的结果只能叫“复看”，不是独立验证。
"""
from config import *  # noqa: F401,F403

ARTIFACT_DIR_V3 = ARTIFACT_DIR / "v3"  # noqa: F405

# 过滤族 1：行情震荡度（regime.py）。阈值 = 训练截止前（time ≤ fit_end）该度量的 (1 - drop) 分位数，
#          chop_score ≥ 阈值的 K 线不允许开新仓。scope=own 看本币，scope=btc 看 BTC（大盘）。
REGIME_INDICATORS = ["er72", "er168", "chop72", "chop168", "adx24", "adx72"]
REGIME_DROP = [0.20, 0.35, 0.50]
REGIME_SCOPE = ["own", "btc"]
# 过滤族 2：同一币种连续 K 次止损（stop / stop_gap）后，P 根 K 线内不开新仓。
STREAK_K = [3, 4]
STREAK_PAUSE = [48, 168]

ENTRY_THRESHOLDS_V3 = [0.175, 0.200, 0.225, 0.250]
TH_EXIT_V3 = 0.9             # 沿用 v1（0.8/0.9/关闭 为平台区）

# 预登记门槛（同 v2）：选中配置 ≠ v1，且各折 收益/回撤 中位数 ≥ v1，且至少 2/3 折回撤不高于 v1。
