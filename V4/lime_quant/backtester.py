from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
import numpy as np
import pandas as pd

from .config import QuantConfig


@dataclass
class IsolatedPosition:
    symbol: str
    asset_class: str
    sector: str
    side: int                      # +1 Long, -1 Short
    entry_time: int
    entry_price: float
    isolated_margin: float         # Locked isolated margin (USDT)
    notional: float                # Notional size (USDT) = isolated_margin * 20
    stop_price: float
    peak_price: float
    atr_eff: float
    sl_pct_init: float
    act_pct: float
    trail_base_pct: float
    trail_tight_pct: float
    entry_prob: float
    entry_exp_net: float
    last_prob: float
    last_exp_net: float
    bars_held: int = 0
    trailing_active: bool = False
    entry_fee_paid: float = 0.0


def _select_margin_tier(
    prob: float,
    exp_gross: float,
    sl_pct: float,
    total_equity: float,
    cfg: QuantConfig,
    equal_mode: bool,
) -> float:
    if equal_mode:
        base_frac = 1.0 / cfg.max_slots
    else:
        # Higher calibrated win-rate & larger predicted wave -> larger isolated margin allocation
        if prob >= 0.62 and exp_gross >= 0.0030:
            base_frac = cfg.tier_a_margin_frac
        elif prob >= 0.58 and exp_gross >= 0.0026:
            base_frac = cfg.tier_b_margin_frac
        else:
            base_frac = cfg.tier_c_margin_frac

    desired_margin = total_equity * base_frac
    max_loss_usd = total_equity * cfg.max_risk_per_trade_frac
    max_notional_by_risk = max_loss_usd / max(sl_pct + cfg.round_trip_cost, 1e-4)
    max_margin_by_risk = max_notional_by_risk / cfg.leverage

    margin = min(desired_margin, max_margin_by_risk, total_equity * 0.16)
    return max(margin, 0.0)


def prepare_fast_sim_slices(scored_panel: pd.DataFrame) -> Tuple[np.ndarray, list]:
    df = scored_panel[scored_panel["wf_fold"] >= 0].sort_values(["open_time", "symbol"]).reset_index(drop=True)
    if df.empty:
        return np.array([]), []

    cols = [
        "symbol", "asset_class", "sector",
        "open", "high", "low", "close",
        "is_tradable_event", "atr_pct", "sl_pct_plan", "act_pct_plan", "trail_pct_plan",
        "exp_gross_move", "prob_long", "prob_short", "ofi_1", "z_sigma",
    ]
    ot = df["open_time"].values
    boundaries = np.flatnonzero(np.r_[True, ot[1:] != ot[:-1], True])
    uniq_ts = ot[boundaries[:-1]]

    recs = list(zip(*(df[c].values for c in cols)))
    slices = [recs[boundaries[i]:boundaries[i + 1]] for i in range(len(uniq_ts))]
    return uniq_ts, slices


def simulate_portfolio_fast(
    uniq_ts: np.ndarray,
    slices: list,
    cfg: QuantConfig,
    start_utc: Optional[str] = None,
    enable_dynamic_rotation: bool = True,
    equal_slot_sizing: bool = False,
    fixed_60m_cap_mode: bool = False,
) -> Tuple[pd.DataFrame, pd.DataFrame, dict]:
    if len(uniq_ts) == 0:
        return pd.DataFrame(), pd.DataFrame(), {}

    start_ms = int(pd.Timestamp(start_utc, tz="UTC").timestamp() * 1000) if start_utc else 0
    max_bars_limit = 4 if fixed_60m_cap_mode else cfg.max_hold_bars

    half_cost = cfg.round_trip_cost * 0.5
    free_cash = float(cfg.initial_capital)
    positions: Dict[str, IsolatedPosition] = {}
    pending_entries: List[dict] = []
    pending_exits: Dict[str, str] = {}

    trades_log: List[dict] = []
    equity_curve: List[dict] = []

    # Tuple indices:
    # 0:sym, 1:ac, 2:sec, 3:o, 4:h, 5:l, 6:c, 7:trad, 8:atr, 9:sl, 10:act, 11:trail,
    # 12:exp_gross, 13:pl, 14:ps, 15:ofi2
    for idx_t in range(len(uniq_ts)):
        ts = int(uniq_ts[idx_t])
        if ts < start_ms:
            continue
        snap = slices[idx_t]
        rows_by_sym = {r[0]: r for r in snap}

        # STEP 1: Execute scheduled exits & rotations at THIS bar's OPEN
        if pending_exits:
            for sym, reason in list(pending_exits.items()):
                pos = positions.get(sym)
                if pos is None:
                    continue
                r = rows_by_sym.get(sym)
                if r is None or np.isnan(r[3]) or r[3] <= 0:
                    continue
                exit_px = float(r[3])
                gross_ret = pos.side * (exit_px - pos.entry_price) / pos.entry_price
                gross_pnl = pos.notional * gross_ret
                exit_fee = pos.notional * half_cost
                slot_payout = max(0.0, pos.isolated_margin + gross_pnl - exit_fee)
                net_trade_pnl = (slot_payout - pos.isolated_margin) - pos.entry_fee_paid

                free_cash += slot_payout
                trades_log.append({
                    "symbol": sym,
                    "assetClass": pos.asset_class,
                    "sector": pos.sector,
                    "side": "LONG" if pos.side == 1 else "SHORT",
                    "entryTime": pd.to_datetime(pos.entry_time, unit="ms", utc=True),
                    "exitTime": pd.to_datetime(ts, unit="ms", utc=True),
                    "holdMins": pos.bars_held * 15,
                    "entryProb": round(pos.entry_prob, 4),
                    "isolatedMargin": round(pos.isolated_margin, 4),
                    "notional": round(pos.notional, 4),
                    "grossRetPct": round(gross_ret * 100.0, 4),
                    "netPnlUsd": round(net_trade_pnl, 4),
                    "exitReason": reason,
                })
                del positions[sym]
            pending_exits.clear()

        # STEP 2: Execute scheduled new entries at THIS bar's OPEN
        if pending_entries:
            for req in pending_entries:
                sym = req["symbol"]
                if sym in positions or len(positions) >= cfg.max_slots:
                    continue
                r = rows_by_sym.get(sym)
                if r is None or np.isnan(r[3]) or r[3] <= 0:
                    continue

                margin = min(req["margin"], free_cash)
                if margin < 1.5:
                    continue
                entry_px = float(r[3])
                notional = margin * cfg.leverage
                entry_fee = notional * half_cost
                if free_cash < margin + entry_fee:
                    margin = max(0.0, free_cash / (1.0 + cfg.leverage * half_cost))
                    if margin < 1.5:
                        continue
                    notional = margin * cfg.leverage
                    entry_fee = notional * half_cost

                free_cash -= (margin + entry_fee)
                side = req["side"]
                sl_d = req["sl_pct"]

                positions[sym] = IsolatedPosition(
                    symbol=sym,
                    asset_class=req["asset_class"],
                    sector=req["sector"],
                    side=side,
                    entry_time=ts,
                    entry_price=entry_px,
                    isolated_margin=margin,
                    notional=notional,
                    stop_price=entry_px * (1.0 - side * sl_d),
                    peak_price=entry_px,
                    atr_eff=req["atr_eff"],
                    sl_pct_init=sl_d,
                    act_pct=req["act_pct"],
                    trail_base_pct=req["trail_pct"],
                    trail_tight_pct=req["atr_eff"] * cfg.trail_tight_atr_mult,
                    entry_prob=req["prob"],
                    entry_exp_net=req["exp_net"],
                    last_prob=req["prob"],
                    last_exp_net=req["exp_net"],
                    entry_fee_paid=entry_fee,
                )
            pending_entries.clear()

        # STEP 3: Intra-bar High/Low Risk & Chandelier Trailing Profit-Runner Engine
        for sym in list(positions.keys()):
            pos = positions[sym]
            r = rows_by_sym.get(sym)
            if r is None:
                continue
            pos.bars_held += 1
            bo, bh, bl, bc = float(r[3]), float(r[4]), float(r[5]), float(r[6])

            # 3a) Check 20x Isolated Liquidation Gap first
            liq_px = pos.entry_price * (1.0 - pos.side * cfg.isolated_liq_move)
            gap_past_liq = (bo <= liq_px) if pos.side == 1 else (bo >= liq_px)
            if gap_past_liq:
                net_trade_pnl = -pos.isolated_margin - pos.entry_fee_paid
                trades_log.append({
                    "symbol": sym,
                    "assetClass": pos.asset_class,
                    "sector": pos.sector,
                    "side": "LONG" if pos.side == 1 else "SHORT",
                    "entryTime": pd.to_datetime(pos.entry_time, unit="ms", utc=True),
                    "exitTime": pd.to_datetime(ts, unit="ms", utc=True),
                    "holdMins": pos.bars_held * 15,
                    "entryProb": round(pos.entry_prob, 4),
                    "isolatedMargin": round(pos.isolated_margin, 4),
                    "notional": round(pos.notional, 4),
                    "grossRetPct": round(-cfg.isolated_liq_move * 100.0, 4),
                    "netPnlUsd": round(net_trade_pnl, 4),
                    "exitReason": "ISOLATED_LIQ_GAP",
                })
                del positions[sym]
                continue

            # 3b) Conservative Intra-bar Stop / Trailing-Stop Check FIRST
            hit_stop = (bl <= pos.stop_price) if pos.side == 1 else (bh >= pos.stop_price)
            if hit_stop:
                fill_px = min(bo, pos.stop_price) if pos.side == 1 else max(bo, pos.stop_price)
                gross_ret = pos.side * (fill_px - pos.entry_price) / pos.entry_price
                gross_pnl = pos.notional * gross_ret
                exit_fee = pos.notional * half_cost
                liq_fee = pos.notional * cfg.liq_clearance_fee if gross_ret <= -cfg.isolated_liq_move else 0.0
                slot_payout = max(0.0, pos.isolated_margin + gross_pnl - exit_fee - liq_fee)
                net_trade_pnl = (slot_payout - pos.isolated_margin) - pos.entry_fee_paid

                free_cash += slot_payout
                reason = "TRAILING_PROFIT_TAKE" if (pos.trailing_active and gross_ret > 0) else "ATR_HARD_STOP"
                trades_log.append({
                    "symbol": sym,
                    "assetClass": pos.asset_class,
                    "sector": pos.sector,
                    "side": "LONG" if pos.side == 1 else "SHORT",
                    "entryTime": pd.to_datetime(pos.entry_time, unit="ms", utc=True),
                    "exitTime": pd.to_datetime(ts, unit="ms", utc=True),
                    "holdMins": pos.bars_held * 15,
                    "entryProb": round(pos.entry_prob, 4),
                    "isolatedMargin": round(pos.isolated_margin, 4),
                    "notional": round(pos.notional, 4),
                    "grossRetPct": round(gross_ret * 100.0, 4),
                    "netPnlUsd": round(net_trade_pnl, 4),
                    "exitReason": reason,
                })
                del positions[sym]
                continue

            # 3c) Fixed small TP ablation mode vs Uncapped Chandelier Trailing Runner
            if fixed_60m_cap_mode:
                fixed_tp_dist = 1.15 * pos.atr_eff
                tp_px = pos.entry_price * (1.0 + pos.side * fixed_tp_dist)
                hit_fixed_tp = (bh >= tp_px) if pos.side == 1 else (bl <= tp_px)
                if hit_fixed_tp:
                    gross_pnl = pos.notional * fixed_tp_dist
                    exit_fee = pos.notional * half_cost
                    slot_payout = max(0.0, pos.isolated_margin + gross_pnl - exit_fee)
                    free_cash += slot_payout
                    trades_log.append({
                        "symbol": sym,
                        "assetClass": pos.asset_class,
                        "sector": pos.sector,
                        "side": "LONG" if pos.side == 1 else "SHORT",
                        "entryTime": pd.to_datetime(pos.entry_time, unit="ms", utc=True),
                        "exitTime": pd.to_datetime(ts, unit="ms", utc=True),
                        "holdMins": pos.bars_held * 15,
                        "entryProb": round(pos.entry_prob, 4),
                        "isolatedMargin": round(pos.isolated_margin, 4),
                        "notional": round(pos.notional, 4),
                        "grossRetPct": round(fixed_tp_dist * 100.0, 4),
                        "netPnlUsd": round((slot_payout - pos.isolated_margin) - pos.entry_fee_paid, 4),
                        "exitReason": "FIXED_SMALL_TP",
                    })
                    del positions[sym]
                    continue
            else:
                if pos.side == 1:
                    pos.peak_price = max(pos.peak_price, bh)
                else:
                    pos.peak_price = min(pos.peak_price, bl)

                mfe_pct = pos.side * (pos.peak_price - pos.entry_price) / pos.entry_price
                if not pos.trailing_active and mfe_pct >= pos.act_pct:
                    pos.trailing_active = True

                if pos.trailing_active:
                    cur_trail = pos.trail_tight_pct if mfe_pct >= 3.6 * pos.atr_eff else pos.trail_base_pct
                    be_lock = pos.entry_price * (1.0 + pos.side * (cfg.round_trip_cost * 1.25))
                    if pos.side == 1:
                        cand_stop = max(be_lock, pos.peak_price * (1.0 - cur_trail))
                        pos.stop_price = max(pos.stop_price, cand_stop)
                    else:
                        cand_stop = min(be_lock, pos.peak_price * (1.0 + cur_trail))
                        pos.stop_price = min(pos.stop_price, cand_stop)

            # 3d) Update live score, check opposite flip, 6-hour hard ceiling, and stagnant cleanup
            eg_now = float(r[12]) if not np.isnan(r[12]) else np.nan
            pl, ps = float(r[13]), float(r[14])
            cur_prob = pl if pos.side == 1 else ps
            opp_prob = ps if pos.side == 1 else pl

            if not np.isnan(eg_now):
                dir_gross = pos.side * eg_now
                pos.last_exp_net = dir_gross - cfg.round_trip_cost
                if not np.isnan(cur_prob):
                    pos.last_prob = cur_prob
            else:
                pos.last_exp_net *= 0.94

            # Opposite high-conviction reversal signal flip
            if (
                not pos.trailing_active
                and not np.isnan(eg_now)
                and (-pos.side * eg_now) >= cfg.entry_gross_hurdle * 1.15
                and not np.isnan(opp_prob)
                and opp_prob >= cfg.entry_prob_threshold + 0.02
            ):
                pending_exits[sym] = "OPPOSITE_REVERSAL_FLIP"
                continue

            if pos.bars_held >= max_bars_limit:
                pending_exits[sym] = "MAX_6H_TIME_CAP" if not fixed_60m_cap_mode else "FIXED_60M_EXIT"
                continue

            # Only clean up dead stagnant trades after 4.5 hours (18 bars) if losing & reversed
            if not fixed_60m_cap_mode and (pos.bars_held >= 18) and (not pos.trailing_active):
                unr_ret = pos.side * (bc - pos.entry_price) / pos.entry_price
                if unr_ret < -0.0020 and pos.last_exp_net < -0.0010:
                    pending_exits[sym] = "STAGNANT_FREE_SLOT"

        # STEP 4: Mark-to-Market Total Account Equity at bar Close
        locked_val = 0.0
        for sym, pos in positions.items():
            r = rows_by_sym.get(sym)
            px = float(r[6]) if r is not None else pos.entry_price
            unr = pos.notional * pos.side * (px - pos.entry_price) / pos.entry_price
            locked_val += max(0.0, pos.isolated_margin + unr)
        total_equity = free_cash + locked_val

        equity_curve.append({
            "timestamp": pd.to_datetime(ts, unit="ms", utc=True),
            "equity": total_equity,
            "freeCash": free_cash,
            "openSlots": len(positions),
        })
        if total_equity <= 2.0:
            break

        # STEP 5: Rank New Candidate Signals & Dynamic Capital Rotation (高胜率优先 + 汰弱留强)
        candidates = []
        for r in snap:
            if not r[7] or r[0] in positions or np.isnan(r[12]):
                continue
            eg = float(r[12])
            pl = float(r[13]) if not np.isnan(r[13]) else 0.0
            ps = float(r[14]) if not np.isnan(r[14]) else 0.0
            ofi1 = float(r[15]) if not np.isnan(r[15]) else 0.0
            zsig = float(r[16]) if not np.isnan(r[16]) else 0.0

            # Level-playing-field conviction filter across ALL blue chips + core cryptos (no artificial 3.6 cap!)
            if (
                zsig >= cfg.entry_z_hurdle
                and cfg.entry_gross_hurdle <= eg <= cfg.max_entry_gross_cap
                and pl >= cfg.entry_prob_threshold
                and ofi1 > -0.25
            ):
                side, prob, dir_gross, dir_z = 1, pl, eg, zsig
            elif (
                (-zsig) >= cfg.entry_z_hurdle
                and cfg.entry_gross_hurdle <= (-eg) <= cfg.max_entry_gross_cap
                and ps >= cfg.entry_prob_threshold
                and ofi1 < 0.20
            ):
                side, prob, dir_gross, dir_z = -1, ps, -eg, -zsig
            else:
                continue

            exp_net = dir_gross - cfg.round_trip_cost
            sl_d = float(r[9])
            score = (prob ** 2.0) * dir_z
            candidates.append({
                "symbol": r[0],
                "asset_class": r[1],
                "sector": r[2],
                "side": side,
                "prob": prob,
                "exp_gross": dir_gross,
                "exp_net": exp_net,
                "atr_eff": float(r[8]),
                "sl_pct": sl_d,
                "act_pct": float(r[10]),
                "trail_pct": float(r[11]),
                "score": score,
            })

        if not candidates:
            continue
        candidates.sort(key=lambda x: x["score"], reverse=True)

        sec_side_counts: Dict[Tuple[str, int], int] = {}
        eq_net_side_slots = 0
        for sym, pos in positions.items():
            if sym not in pending_exits:
                key = (pos.sector, pos.side)
                sec_side_counts[key] = sec_side_counts.get(key, 0) + 1
                if pos.asset_class == "US_Equity":
                    eq_net_side_slots += pos.side

        active_slot_count = len([s for s in positions if s not in pending_exits])
        projected_free_cash = free_cash + sum(
            positions[s].isolated_margin for s in pending_exits if s in positions
        )

        for cand in candidates:
            sec_key = (cand["sector"], cand["side"])
            if sec_side_counts.get(sec_key, 0) >= cfg.max_same_sector_side:
                continue
            # Enforce cross-sectional Long/Short balance on US Equities (prevents unhedged macro crash wipeouts!)
            if cand["asset_class"] == "US_Equity":
                if abs(eq_net_side_slots + cand["side"]) > cfg.max_net_side_slots_equity:
                    continue

            req_margin = _select_margin_tier(
                cand["prob"], cand["exp_gross"], cand["sl_pct"], total_equity, cfg, equal_slot_sizing
            )
            if req_margin < 1.5:
                continue

            need_rotation = (active_slot_count >= cfg.max_slots) or (projected_free_cash < req_margin * 0.85)
            if need_rotation:
                if not enable_dynamic_rotation:
                    continue
                evictable = []
                for sym, pos in positions.items():
                    if sym in pending_exits or pos.bars_held < 2 or pos.trailing_active:
                        continue
                    r_open = rows_by_sym.get(sym)
                    px_now = float(r_open[6]) if r_open is not None else pos.entry_price
                    unr_ret = pos.side * (px_now - pos.entry_price) / pos.entry_price
                    if unr_ret > pos.act_pct * 0.50:
                        continue
                    evictable.append((pos.last_exp_net, sym, pos))

                if not evictable:
                    continue
                evictable.sort(key=lambda x: x[0])
                weakest_net, weakest_sym, weakest_pos = evictable[0]

                if (cand["exp_net"] - weakest_net) < cfg.rotation_edge_hurdle:
                    continue

                pending_exits[weakest_sym] = "ROTATION_REPLACE_WEAK"
                old_key = (weakest_pos.sector, weakest_pos.side)
                sec_side_counts[old_key] = max(0, sec_side_counts.get(old_key, 1) - 1)
                if weakest_pos.asset_class == "US_Equity":
                    eq_net_side_slots -= weakest_pos.side
                projected_free_cash += weakest_pos.isolated_margin
                active_slot_count -= 1

            alloc_margin = min(req_margin, projected_free_cash * 0.96)
            if alloc_margin < 1.5:
                continue

            cand["margin"] = alloc_margin
            pending_entries.append(cand)
            projected_free_cash -= alloc_margin
            active_slot_count += 1
            sec_side_counts[sec_key] = sec_side_counts.get(sec_key, 0) + 1
            if cand["asset_class"] == "US_Equity":
                eq_net_side_slots += cand["side"]

    eq_df = pd.DataFrame(equity_curve)
    tr_df = pd.DataFrame(trades_log)
    summary = summarize_performance(eq_df, tr_df, cfg.initial_capital)
    return eq_df, tr_df, summary


def summarize_performance(eq_df: pd.DataFrame, tr_df: pd.DataFrame, initial_capital: float) -> dict:
    if eq_df.empty:
        return {}
    final_eq = float(eq_df["equity"].iloc[-1])
    total_ret_pct = (final_eq / initial_capital - 1.0) * 100.0

    eq_vals = eq_df["equity"].values
    peaks = np.maximum.accumulate(eq_vals)
    dds = (eq_vals - peaks) / np.maximum(peaks, 1e-6)
    max_dd_pct = float(dds.min() * 100.0)

    daily_eq = eq_df.set_index("timestamp")["equity"].resample("1D").last().dropna()
    daily_rets = daily_eq.pct_change().dropna()
    if len(daily_rets) > 5 and daily_rets.std() > 1e-9:
        sharpe = float((daily_rets.mean() / daily_rets.std()) * np.sqrt(365.0))
        downside = daily_rets[daily_rets < 0].std()
        sortino = float((daily_rets.mean() / downside) * np.sqrt(365.0)) if downside and downside > 1e-9 else 0.0
    else:
        sharpe, sortino = 0.0, 0.0

    if tr_df.empty:
        return {
            "initialCapital": initial_capital,
            "finalEquity": round(final_eq, 2),
            "totalReturnPct": round(total_ret_pct, 2),
            "maxDrawdownPct": round(max_dd_pct, 2),
            "sharpeAnnual": round(sharpe, 2),
            "totalTrades": 0,
        }

    wins = tr_df[tr_df["netPnlUsd"] > 0]
    losses = tr_df[tr_df["netPnlUsd"] <= 0]
    win_rate = len(wins) / len(tr_df) * 100.0
    gross_profit = float(wins["netPnlUsd"].sum()) if not wins.empty else 0.0
    gross_loss = abs(float(losses["netPnlUsd"].sum())) if not losses.empty else 1e-6
    profit_factor = gross_profit / max(gross_loss, 1e-6)

    fast_wins_45m = wins[wins["holdMins"] <= 45]
    by_asset = {}
    for ac, grp in tr_df.groupby("assetClass"):
        by_asset[ac] = {
            "trades": int(len(grp)),
            "winRatePct": round(float((grp["netPnlUsd"] > 0).mean() * 100.0), 2),
            "netPnlUsd": round(float(grp["netPnlUsd"].sum()), 2),
        }

    top_symbols = (
        tr_df.groupby("symbol")["netPnlUsd"]
        .agg(["count", "sum"])
        .sort_values("sum", ascending=False)
    )
    top_contrib = [
        {"symbol": idx, "trades": int(row["count"]), "netPnlUsd": round(float(row["sum"]), 2)}
        for idx, row in top_symbols.head(8).iterrows()
    ]

    exit_counts = tr_df["exitReason"].value_counts().to_dict()

    return {
        "initialCapital": initial_capital,
        "finalEquity": round(final_eq, 2),
        "totalReturnPct": round(total_ret_pct, 2),
        "maxDrawdownPct": round(max_dd_pct, 2),
        "sharpeAnnual": round(sharpe, 2),
        "sortinoAnnual": round(sortino, 2),
        "totalTrades": int(len(tr_df)),
        "winRatePct": round(win_rate, 2),
        "profitFactor": round(profit_factor, 2),
        "avgWinUsd": round(float(wins["netPnlUsd"].mean()), 3) if not wins.empty else 0.0,
        "avgLossUsd": round(float(losses["netPnlUsd"].mean()), 3) if not losses.empty else 0.0,
        "medianHoldMins": int(tr_df["holdMins"].median()),
        "maxHoldMinsObserved": int(tr_df["holdMins"].max()),
        "fastWinsWithin45m": int(len(fast_wins_45m)),
        "isolatedLiqCount": int((tr_df["exitReason"] == "ISOLATED_LIQ_GAP").sum()),
        "byAssetClass": by_asset,
        "topSymbolContributors": top_contrib,
        "exitReasons": {k: int(v) for k, v in exit_counts.items()},
    }
