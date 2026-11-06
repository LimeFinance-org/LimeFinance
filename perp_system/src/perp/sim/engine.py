"""Single-timeline, multi-symbol, minute-by-minute backtest engine (PLAN.md 6, 6A).

Per 1-minute bar t, in the same order a live loop experiences it:

  0. funding     : if open_time(t) is a funding timestamp, positions held at that
                   instant (i.e. before t's fills) pay/receive funding at mark
  1. open of t   : market orders decided at the close of t-1 fill at open(t) +
                   latency slippage (never at the decision bar -> no same-bar fill)
  2. inside t    : exchange-side stop / take-profit orders trigger on last-price
                   high/low; a gap through the level fills at open; if both
                   stop and take-profit are inside the bar the stop wins
  3. inside t    : cross-margin liquidation is checked at the adverse mark-price
                   extreme of every position (conservative)
  4. close of t  : equity/drawdown updated; the strategy sees only bars <= t and
                   returns orders for t+1

Strategies never receive data later than the bar being closed. The same
Strategy object is meant to be driven by the live runner with real-time bars.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

import numpy as np

from perp.config import MAKER_FEE, TAKER_FEE
from perp.sim.account import Account


# ---------------------------------------------------------------------------
@dataclass
class Bars:
    """Dense minute bars for one chunk: arrays shaped [T, S]; NaN where no bar."""
    times: np.ndarray            # [T] open_time ms
    symbols: list[str]
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    quote_volume: np.ndarray
    mark_high: np.ndarray        # mark-price extremes for liquidation checks
    mark_low: np.ndarray
    mark_close: np.ndarray
    funding: dict[int, dict[str, float]] = field(default_factory=dict)  # time ms -> {symbol: rate}

    def col(self, symbol: str) -> int:
        return self.symbols.index(symbol)


@dataclass
class Order:
    symbol: str
    qty: float                    # signed; positive buys
    reason: str
    reduce_only: bool = False
    stop: float | None = None     # protective stop for the resulting position
    take_profit: float | None = None
    max_hold_min: int | None = None
    stop_dist: float | None = None     # placed after the fill: stop = fill -/+ stop_dist
    tp_dist: float | None = None       # placed after the fill: target = fill +/- tp_dist


@dataclass
class Protection:
    stop: float | None = None
    take_profit: float | None = None
    opened_at: int = 0
    max_hold_min: int | None = None


class Strategy(Protocol):
    def on_bar_close(self, i: int, bars: Bars, ctx: "Context") -> list[Order]: ...


@dataclass
class Context:
    account: Account
    protections: dict[str, Protection]
    marks: dict[str, float]
    equity: float
    peak_equity: float

    @property
    def drawdown(self) -> float:
        return 0.0 if self.peak_equity <= 0 else 1.0 - self.equity / self.peak_equity


@dataclass
class SlippageModel:
    base_bps: float = 2.0          # half-spread + latency for liquid symbols
    impact_k: float = 0.5          # x 1-min volatility x sqrt(participation)
    stop_extra_bps: float = 3.0    # stop-market orders fill into momentum

    def price(self, ref: float, side: int, notional: float, minute_qv: float, vol_1m: float,
              stop: bool = False) -> float:
        part = notional / max(minute_qv, 1.0)
        bps = self.base_bps + (self.stop_extra_bps if stop else 0.0)
        frac = bps * 1e-4 + self.impact_k * vol_1m * np.sqrt(part)
        return ref * (1 + side * frac)


@dataclass
class EquityPoint:
    time: int
    equity: float
    wallet: float
    notional: float
    margin_ratio: float


# ---------------------------------------------------------------------------
class Engine:
    def __init__(self, account: Account, strategy: Strategy, slippage: SlippageModel | None = None,
                 compounding: str = "full", record_every: int = 5):
        assert compounding in ("full", "half")
        self.acct = account
        self.strategy = strategy
        self.slip = slippage or SlippageModel()
        self.compounding = compounding
        self.protections: dict[str, Protection] = {}
        self.pending: list[Order] = []
        self.peak = account.wallet
        self.high_water_wallet = account.wallet   # for the "half" withdrawal rule
        self.curve: list[EquityPoint] = []
        self.record_every = record_every
        self.rejections: dict[str, int] = {}
        self.trades: list[dict] = []
        self._open_trade: dict[str, dict] = {}

    # -- helpers ------------------------------------------------------------
    def _vol(self, bars: Bars, i: int, j: int) -> float:
        lo = max(0, i - 30)
        c = bars.close[lo:i + 1, j]
        c = c[~np.isnan(c)]
        if len(c) < 3:
            return 0.002
        r = np.diff(np.log(c))
        return float(np.std(r)) if len(r) > 1 else 0.002

    def _marks(self, bars: Bars, i: int, which: str = "close") -> dict[str, float]:
        arr = {"close": bars.mark_close, "high": bars.mark_high, "low": bars.mark_low}[which]
        out = {}
        for s in self.acct.positions:
            j = bars.col(s)
            v = arr[i, j]
            if np.isnan(v):  # no bar this minute: carry the last known mark
                col = bars.mark_close[: i + 1, j]
                ok = col[~np.isnan(col)]
                v = ok[-1] if len(ok) else self.acct.positions[s].entry
            out[s] = float(v)
        return out

    def _do_fill(self, t: int, sym: str, qty: float, price: float, fee: float, reason: str):
        before = self.acct.positions.get(sym)
        before_qty = before.qty if before else 0.0
        f = self.acct.fill(t, sym, qty, price, fee, reason)
        after = self.acct.positions.get(sym)
        # trade bookkeeping (round trips)
        if before_qty == 0 and after:
            self._open_trade[sym] = {"symbol": sym, "side": 1 if after.qty > 0 else -1, "open_time": t,
                                     "entry": price, "pnl": 0.0, "fees": 0.0, "max_notional": 0.0}
        tr = self._open_trade.get(sym)
        if tr:
            tr["pnl"] += f.realized
            tr["fees"] += f.fee
            if after:
                tr["max_notional"] = max(tr["max_notional"], abs(after.qty) * price)
            if not after:
                tr.update(close_time=t, exit=price, exit_reason=reason, net=tr["pnl"] - tr["fees"])
                self.trades.append(tr)
                del self._open_trade[sym]
                self.protections.pop(sym, None)
        return f

    # -- main loop ------------------------------------------------------------
    def run(self, bars: Bars) -> None:
        T = len(bars.times)
        for i in range(T):
            t = int(bars.times[i])
            if self.acct.liquidated:
                break
            self._settle_funding(bars, t)          # settles at the timestamp, before t's fills
            self._execute_pending(bars, i, t)
            self._check_protections(bars, i, t)
            self._check_liquidation(bars, i, t)
            self._close_bar(bars, i, t)

    def _execute_pending(self, bars: Bars, i: int, t: int):
        orders, self.pending = self.pending, []
        if not orders:
            return
        marks_now = {s: float(bars.open[i, bars.col(s)]) for s in bars.symbols if not np.isnan(bars.open[i, bars.col(s)])}
        for o in orders:
            j = bars.col(o.symbol)
            px = bars.open[i, j]
            if np.isnan(px):
                self.rejections["no_bar"] = self.rejections.get("no_bar", 0) + 1
                continue
            pos = self.acct.positions.get(o.symbol)
            qty = o.qty
            if o.reduce_only:
                if not pos or (pos.qty > 0) == (qty > 0):
                    continue
                qty = -pos.qty if abs(qty) >= abs(pos.qty) else qty
            side = 1 if qty > 0 else -1
            notional = abs(qty) * px
            fill_px = self.slip.price(float(px), side, notional, float(np.nan_to_num(bars.quote_volume[i - 1, j] if i else 0.0)),
                                      self._vol(bars, max(i - 1, 0), j))
            increasing = not pos or (pos.qty > 0) == (qty > 0)
            if increasing:
                m = {**{s: marks_now.get(s, self.acct.positions[s].entry) for s in self.acct.positions}, o.symbol: float(px)}
                why = self.acct.can_open(o.symbol, notional, m, TAKER_FEE)
                if why:
                    self.rejections[why] = self.rejections.get(why, 0) + 1
                    continue
            self._do_fill(t, o.symbol, qty, fill_px, TAKER_FEE, o.reason)
            if increasing and o.symbol in self.acct.positions:
                p = self.protections.setdefault(o.symbol, Protection(opened_at=t))
                if o.stop is not None:
                    p.stop = o.stop
                if o.take_profit is not None:
                    p.take_profit = o.take_profit
                if o.stop_dist is not None:
                    p.stop = fill_px - side * o.stop_dist
                if o.tp_dist is not None:
                    p.take_profit = fill_px + side * o.tp_dist
                if o.max_hold_min is not None:
                    p.max_hold_min = o.max_hold_min

    def _check_protections(self, bars: Bars, i: int, t: int):
        for sym in list(self.protections):
            pos = self.acct.positions.get(sym)
            if not pos:
                self.protections.pop(sym, None)
                continue
            pr = self.protections[sym]
            j = bars.col(sym)
            o, h, l = bars.open[i, j], bars.high[i, j], bars.low[i, j]
            if np.isnan(o):
                continue
            long = pos.qty > 0
            qv = float(np.nan_to_num(bars.quote_volume[i, j]))
            vol = self._vol(bars, i, j)
            # stop first (conservative when both are inside the bar)
            if pr.stop is not None and ((long and l <= pr.stop) or (not long and h >= pr.stop)):
                ref = min(o, pr.stop) if long else max(o, pr.stop)          # gap -> open
                px = self.slip.price(float(ref), -1 if long else 1, pos.notional(ref), qv, vol, stop=True)
                self._do_fill(t, sym, -pos.qty, px, TAKER_FEE, "stop")
                continue
            if pr.take_profit is not None:
                tp = pr.take_profit
                # limit TP fills only if price trades THROUGH the level (one tick)
                tick = self.acct.rules[sym].tick_size
                hit = (long and h >= tp + tick) or (not long and l <= tp - tick)
                gapped = (long and o >= tp) or (not long and o <= tp)
                if hit or gapped:
                    px = max(o, tp) if long and gapped else (min(o, tp) if gapped else tp)
                    self._do_fill(t, sym, -pos.qty, float(px), MAKER_FEE if not gapped else TAKER_FEE, "take_profit")
                    continue
            # time stop: exit at the close of the max_hold_min-th bar after entry (entry bar = 1)
            if pr.max_hold_min is not None and (t - pr.opened_at) // 60_000 + 1 >= pr.max_hold_min:
                # time stop executes at this bar's close as a market order
                px = self.slip.price(float(bars.close[i, j]), -1 if long else 1, pos.notional(bars.close[i, j]), qv, vol)
                self._do_fill(t, sym, -pos.qty, px, TAKER_FEE, "time_stop")

    def _check_liquidation(self, bars: Bars, i: int, t: int):
        if not self.acct.positions:
            return
        worst = {}
        hi, lo = self._marks(bars, i, "high"), self._marks(bars, i, "low")
        for s, p in self.acct.positions.items():
            worst[s] = lo[s] if p.qty > 0 else hi[s]
        if self.acct.check_liquidation(t, worst):
            for s in list(self._open_trade):
                tr = self._open_trade.pop(s)
                tr.update(close_time=t, exit=worst.get(s), exit_reason="liquidation", net=tr["pnl"] - tr["fees"])
                self.trades.append(tr)
            self.protections.clear()

    def _settle_funding(self, bars: Bars, t: int):
        rates = bars.funding.get(t)
        if not rates:
            return
        for s, r in rates.items():
            if s in self.acct.positions:
                j = bars.col(s)
                i = int(np.searchsorted(bars.times, t))
                mark = bars.mark_close[i - 1, j] if i > 0 and not np.isnan(bars.mark_close[i - 1, j]) else self.acct.positions[s].entry
                self.acct.apply_funding(s, r, float(mark))

    def _close_bar(self, bars: Bars, i: int, t: int):
        marks = self._marks(bars, i, "close")
        equity = self.acct.margin_balance(marks)
        if (self.compounding == "half" and (t + 60_000) % 86_400_000 == 0
                and self.acct.wallet > self.high_water_wallet):
            # once a day (00:00 UTC): half of the new realized profit above the previous
            # high-water mark is transferred out, limited by the available balance
            gain = self.acct.wallet - self.high_water_wallet
            self.acct.withdraw(min(gain / 2, max(self.acct.available(marks), 0.0)))
            self.high_water_wallet = self.acct.wallet
            equity = self.acct.margin_balance(marks)
        total = equity + self.acct.withdrawn
        self.peak = max(self.peak, total)
        if i % self.record_every == 0 or i == len(bars.times) - 1:
            self.curve.append(EquityPoint(t, total, self.acct.wallet, self.acct.total_notional(marks),
                                          self.acct.margin_ratio(marks)))
        ctx = Context(self.acct, self.protections, marks, total, self.peak)
        self.pending.extend(self.strategy.on_bar_close(i, bars, ctx))
