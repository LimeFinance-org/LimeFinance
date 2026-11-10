import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pf_sim import breaker, simulate  # noqa: E402


def _t(rows):
    return pd.DataFrame(rows, columns=["strategy", "symbol", "entry_time", "exit_time", "net", "stop_pct"]).assign(
        entry_time=lambda d: pd.to_datetime(d.entry_time), exit_time=lambda d: pd.to_datetime(d.exit_time))


def test_breaker_uses_only_earlier_fills():
    tr = _t([("WICK", "A", "2024-01-01 00:00", "2024-01-01 00:05", 0.01, 0.02),
             ("WICK", "B", "2024-01-01 00:00", "2024-01-01 00:05", 0.01, 0.02),   # 同一分钟：互不计入
             ("WICK", "C", "2024-01-01 00:10", "2024-01-01 00:15", -0.02, 0.02),  # 之前 30 分钟已有 2 笔 → 熔断
             ("WICK", "D", "2024-01-01 01:00", "2024-01-01 01:05", 0.01, 0.02),   # 超出 30 分钟窗口 → 保留
             ("EMA", "A", "2024-01-01 00:10", "2024-01-02 00:00", 0.05, 0.05)])   # 均线带不受影响
    kept = breaker(tr, K=2, W=30)
    assert sorted(kept.symbol[kept.strategy == "WICK"]) == ["A", "B", "D"] and (kept.strategy == "EMA").sum() == 1


def test_simulate_compounds_on_realized_equity():
    tr = _t([("EMA", "A", "2024-01-01", "2024-01-02", 0.10, 0.05),     # 风险 1% → 名义 0.2 → +2%
             ("EMA", "B", "2024-01-03", "2024-01-04", -0.05, 0.05)])   # 名义 0.2×1.02 → −1.02%
    r = simulate(tr, {"EMA": 0.01})
    # 1 + 0.2×0.10 = 1.02；第二笔名义 0.01×1.02/0.05 = 0.204，亏 0.204×0.05 = 0.0102 → 1.0098（round 到 3 位 = 1.01）
    assert r["final_multiple"] == round(1.0098, 3)
    assert r["max_dd_pct"] == round(0.0102 / 1.02 * 100, 1)
