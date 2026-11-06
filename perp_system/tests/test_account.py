import math

import pytest

from perp.data.exchange_rules import SymbolRules, Tier
from perp.sim.account import Account


def rules(sym="AAAUSDT", liq_fee=0.0125, tiers=None, min_notional=5.0):
    tiers = tiers or (Tier(0, 10_000, 0.02, 0.0, 25), Tier(10_000, 50_000, 0.05, 300.0, 10))
    return SymbolRules(sym, 0.01, 0.001, 0.001, 0.001, 1e9, min_notional, liq_fee, 0.05, 0, tiers)


def acct(wallet=1000.0, **kw):
    r = {"AAAUSDT": rules("AAAUSDT"), "BBBUSDT": rules("BBBUSDT")}
    return Account(rules=r, wallet=wallet, **kw)


def test_open_and_close_long_with_fees():
    a = acct()
    a.fill(0, "AAAUSDT", 10, 100.0, 0.0005, "entry")           # notional 1000, fee 0.5
    assert a.wallet == pytest.approx(999.5)
    a.fill(1, "AAAUSDT", -10, 102.0, 0.0005, "tp")             # +20 realized, fee 0.51
    assert a.wallet == pytest.approx(999.5 + 20 - 0.51)
    assert not a.positions


def test_short_pnl_is_linear():
    a = acct()
    a.fill(0, "AAAUSDT", -5, 200.0, 0.0, "entry")
    assert a.upnl({"AAAUSDT": 180.0}) == pytest.approx(100.0)
    a.fill(1, "AAAUSDT", 5, 180.0, 0.0, "tp")
    assert a.wallet == pytest.approx(1100.0)


def test_add_averages_entry_and_partial_reduce():
    a = acct()
    a.fill(0, "AAAUSDT", 10, 100.0, 0.0, "e1")
    a.fill(1, "AAAUSDT", 10, 110.0, 0.0, "e2")
    assert a.positions["AAAUSDT"].entry == pytest.approx(105.0)
    a.fill(2, "AAAUSDT", -5, 115.0, 0.0, "tp1")
    assert a.wallet == pytest.approx(1050.0)
    assert a.positions["AAAUSDT"].qty == pytest.approx(15)
    assert a.positions["AAAUSDT"].entry == pytest.approx(105.0)


def test_flip_sets_new_entry():
    a = acct()
    a.fill(0, "AAAUSDT", 10, 100.0, 0.0, "e")
    a.fill(1, "AAAUSDT", -15, 90.0, 0.0, "flip")
    p = a.positions["AAAUSDT"]
    assert p.qty == pytest.approx(-5) and p.entry == 90.0
    assert a.wallet == pytest.approx(900.0)


def test_maintenance_margin_tiers_and_ratio():
    a = acct()
    a.fill(0, "AAAUSDT", 200, 100.0, 0.0, "e")                 # notional 20,000 -> tier 2
    marks = {"AAAUSDT": 100.0}
    assert a.maint_margin(marks) == pytest.approx(20_000 * 0.05 - 300)
    assert a.margin_ratio(marks) == pytest.approx(700 / 1000)


def test_cross_liquidation_triggers_at_ratio_one():
    a = acct()
    a.fill(0, "AAAUSDT", 100, 100.0, 0.0, "e")                 # notional 10k, MM = 200
    # margin balance = 1000 + 100*(m-100); MM = 100*m*0.02 ; ratio>=1 when 1000+100m-10000 <= 2m
    m_liq = 9000 / 98
    assert not a.check_liquidation(1, {"AAAUSDT": m_liq + 0.05})
    assert a.check_liquidation(2, {"AAAUSDT": m_liq - 0.05})
    assert a.liquidated and not a.positions and a.wallet >= 0


def test_can_open_respects_caps():
    a = acct()
    m = {"AAAUSDT": 100.0, "BBBUSDT": 100.0}
    assert a.can_open("AAAUSDT", 4.0, m, 0.0005) == "below_min_notional"
    assert a.can_open("AAAUSDT", 12_000, m, 0.0005) == "bracket_leverage"   # tier 2 max 10x < 20x
    assert a.can_open("AAAUSDT", 9_000, m, 0.0005) is None
    a.fill(0, "AAAUSDT", 90, 100.0, 0.0, "e")
    a.fill(0, "BBBUSDT", 90, 100.0, 0.0, "e")
    # 18,000 open; 2,500 more would breach the 20,000 total cap
    assert a.can_open("BBBUSDT", 2_500, m, 0.0) in ("total_notional_cap", "bracket_leverage")
    small = acct(wallet=50.0)
    assert small.can_open("AAAUSDT", 1_000, m, 0.0005) == "insufficient_margin"   # needs 50 + 0.5


def test_funding_direction():
    a = acct()
    a.fill(0, "AAAUSDT", 10, 100.0, 0.0, "e")
    assert a.apply_funding("AAAUSDT", 0.0001, 100.0) == pytest.approx(0.1)
    a.fill(1, "AAAUSDT", -20, 100.0, 0.0, "flip")
    assert a.apply_funding("AAAUSDT", 0.0001, 100.0) == pytest.approx(-0.1)
    assert math.isclose(a.wallet, 1000.0)


def test_withdraw_reduces_wallet():
    a = acct()
    a.withdraw(100)
    assert a.wallet == 900 and a.withdrawn == 100
