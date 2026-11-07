import numpy as np
import pytest

from perp.research.regime import grid_session


def test_one_round_trip_earns_one_step():
    c = np.array([100, 98.9, 100.1, 100.0])
    assert grid_session(c, 100.0, 0.01, 6, 0.0, 0.0, 0.0) * 6 * 100 == pytest.approx(1.0)


def test_trend_accumulates_losing_inventory():
    c = np.linspace(100, 90, 200)
    pnl = grid_session(c, 100.0, 0.01, 6, 0.0, 0.0, 0.0) * 6 * 100
    assert pnl == pytest.approx(sum(90 - (100 - i) for i in range(1, 7)))


def test_no_fill_without_trade_through():
    c = np.array([100, 99.0, 100.0])        # touches 99 but does not trade through
    assert grid_session(c, 100.0, 0.01, 6, 0.0, 0.0, 0.0) == 0.0
