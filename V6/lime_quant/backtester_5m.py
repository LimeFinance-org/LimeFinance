from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
import numpy as np
import pandas as pd

from .config import QuantConfig
from .labeling_5m import MAX_HOLD_BARS_5M


@dataclass
class IsolatedPosition5m:
    symbol: str
    asset_class: str
    sector: str
    side: int
    entry_time: int
    entry_price: float
    isolated_margin: float
    notional: float
    stop_price: float
    peak_price: float
    watr_eff: float
    sl_pct_init: float
    act_pct: float
    trail_base_pct: float
    trail_tight_pct: float
    entry_prob: float
    entry_z: float
    last_exp_net: float
    bars_held: int = 0
    trailing_active: bool = False
    entry_fee_paid: float = 0.0


def _select_compounding_margin_5m(
    prob: float,
    dir_z: float,
    sl_pct: float,
    sizing_equity: float,
    dd_scale: float,
    cfg: QuantConfig,
    aggressive_turbo: bool = False,
) -> float:
    """
    20x Isolated-Margin Compounding Risk Allocator:
      - Balanced Compounding Mode: risks 2.2%..4.5% of current compounded equity per trade.
      - Aggressive Full-Firepower 20x Mode: concentrates into top calibrated sniper signals,
        allocating up to 18%..34% isolated margin (risking 5.0%..9.0% of current equity on top tiers),
        strictly isolated so any single trade's worst-case loss is physically capped at its own slot margin.
    """
    if aggressive_turbo:
        if dir_z >= 2.85 and prob >= 0.54:
            risk_frac = 0.088 * dd_scale
            max_slot_frac = 0.34
        elif dir_z >= 2.50 and prob >= 0.51:
            risk_frac = 0.066 * dd_scale
            max_slot_frac = 0.25
        else:
            risk_frac = 0.048 * dd_scale
            max_slot_frac = 0.18
    else:
        if dir_z >= 2.85 and prob >= 0.54:
            risk_frac = 0.042 * dd_scale
            max_slot_frac = 0.16
        elif dir_z >= 2.50 and prob >= 0.51:
            risk_frac = 0.030 * dd_scale
            max_slot_frac = 0.13
        else:
            risk_frac = 0.022 * dd_scale
            max_slot_frac = 0.10

    max_loss_usd = sizing_equity * risk_frac
    notional_by_risk = max_loss_usd / max(sl_pct + cfg.round_trip_cost, 1e-4)
    margin_by_risk = notional_by_risk / cfg.leverage

    margin = min(margin_by_risk, sizing_equity * max_slot_frac)
    return max(margin, 0.0)


def prepare_fast_sim_slices_5m(scored_panel: pd.DataFrame) -> Tuple[np.ndarray, list]:
    df = scored_panel[scored_panel["wf_fold"] >= 0].sort_values(["open_time", "symbol"]).reset_index(drop=True)
    if df.empty:
        return np.array([]), []

    cols = [
        "symbol", "asset_class", "sector",
        "open", "high", "low", "close",
        "is_tradable_event", "wave_atr_pct", "sl_pct_plan", "act_pct_plan", "trail_pct_plan",
        "exp_net_long", "z_long", "prob_long",
        "exp_net_short", "z_short", "prob_short",
        "ofi_3",
    ]
    ot = df["open_time"].values
    boundaries = np.flatnonzero(np.r_[True, ot[1:] != ot[:-1], True])
    uniq_ts = ot[boundaries[:-1]]

    recs = list(zip(*(df[c].values for c in cols)))
    slices = [recs[boundaries[i]:boundaries[i + 1]] for i in range(len(uniq_ts))]
    return uniq_ts, slices


def _compute_best_3d_burst_pct(eq_df: pd.DataFrame) -> float:
    if eq_df.empty or len(eq_df) < 10:
        return 0.0
    sub = eq_df[["timestamp", "equity"]].sort_values("timestamp").reset_index(drop=True).copy()
    sub["ts_ms"] = pd.to_datetime(sub["timestamp"], utc=True).dt.as_unit("ms").astype("int64")
    ref = sub[["ts_ms", "equity"]].rename(columns={"ts_ms": "ref_ms", "equity": "ref_eq"})
    sub["target_ref_ms"] = sub["ts_ms"] - np.int64(3 * 86400 * 1000)
    merged = pd.merge_asof(
        sub.sort_values("target_ref_ms"),
        ref.sort_values("ref_ms"),
        left_on="target_ref_ms",
        right_on="ref_ms",
        direction="backward",
    ).dropna(subset=["ref_eq"])
    if merged.empty:
        return 0.0
    r3d = (merged["equity"] / np.maximum(merged["ref_eq"], 1e-6)) - 1.0
    return round(float(r3d.max() * 100.0), 2)


def simulate_portfolio_5m(
    uniq_ts: np.ndarray,
    slices: list,
    cfg: QuantConfig,
    start_utc: Optional[str] = None,
    enable_compounding: bool = True,
    aggressive_turbo: bool = False,
    adaptive_z_hurdle: float = 2.30,
    min_prob_hurdle: float = 0.495,
    min_exp_net_bps: float = 6.0,
    enable_dynamic_rotation: bool = True,
) -> Tuple[pd.DataFrame, pd.DataFrame, dict]:
    if len(uniq_ts) == 0:
        return pd.DataFrame(), pd.DataFrame(), {}

    start_ms = int(pd.Timestamp(start_utc, tz="UTC").timestamp() * 1000) if start_utc else 0
    half_cost = cfg.round_trip_cost * 0.5
    max_slots = 6 if aggressive_turbo else cfg.max_slots
    max_sector_same_side = 1 if aggressive_turbo else cfg.max_same_sector_side
    max_unprotected_eq_net_side = 2 if aggressive_turbo else 3
    max_new_entries_per_bar = 2

    free_cash = float(cfg.initial_capital)
    peak_equity = float(cfg.initial_capital)
    positions: Dict[str, IsolatedPosition5m] = {}
    last_exit_ts: Dict[str, int] = {}
    cooldown_ms = 45 * 60 * 1000

    pending_entries: List[dict] = []
    pending_exits: Dict[str, str] = {}

    trades_log: List[dict] = []
    equity_curve: List[dict] = []

    # Tuple indices:
    # 0:sym, 1:ac, 2:sec, 3:o, 4:h, 5:l, 6:c, 7:trad, 8:watr, 9:sl, 10:act, 11:trail,
    # 12:enl, 13:zl, 14:pl, 15:ens, 16:zs, 17:ps, 18:ofi3
    for idx_t in range(len(uniq_ts)):
        ts = int(uniq_ts[idx_t])
        if ts < start_ms:
            continue
        snap = slices[idx_t]
        rows_by_sym = {r[0]: r for r in snap}

        # STEP 1: Execute scheduled exits & rotations at THIS 5m bar's OPEN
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
                last_exit_ts[sym] = ts
                trades_log.append({
                    "symbol": sym,
                    "assetClass": pos.asset_class,
                    "sector": pos.sector,
                    "side": "LONG" if pos.side == 1 else "SHORT",
                    "entryTime": pd.to_datetime(pos.entry_time, unit="ms", utc=True),
                    "exitTime": pd.to_datetime(ts, unit="ms", utc=True),
                    "holdMins": pos.bars_held * 5,
                    "entryZ": round(pos.entry_z, 3),
                    "entryProb": round(pos.entry_prob, 4),
                    "isolatedMargin": round(pos.isolated_margin, 4),
                    "notional": round(pos.notional, 4),
                    "grossRetPct": round(gross_ret * 100.0, 4),
                    "netPnlUsd": round(net_trade_pnl, 4),
                    "exitReason": reason,
                })
                del positions[sym]
            pending_exits.clear()

        # STEP 2: Execute scheduled new entries at THIS 5m bar's OPEN
        if pending_entries:
            for req in pending_entries:
                sym = req["symbol"]
                if sym in positions or len(positions) >= max_slots:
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

                positions[sym] = IsolatedPosition5m(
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
                    watr_eff=req["watr_eff"],
                    sl_pct_init=sl_d,
                    act_pct=req["act_pct"],
                    trail_base_pct=req["trail_pct"],
                    trail_tight_pct=req["watr_eff"] * cfg.trail_tight_atr_mult,
                    entry_prob=req["prob"],
                    entry_z=req["dir_z"],
                    last_exp_net=req["exp_net"],
                    entry_fee_paid=entry_fee,
                )
            pending_entries.clear()

        # STEP 3: 5-Minute Intra-bar High/Low Risk & Chandelier Trailing Profit-Runner Engine
        for sym in list(positions.keys()):
            pos = positions[sym]
            r = rows_by_sym.get(sym)
            if r is None:
                continue
            pos.bars_held += 1
            bo, bh, bl, bc = float(r[3]), float(r[4]), float(r[5]), float(r[6])

            liq_px = pos.entry_price * (1.0 - pos.side * cfg.isolated_liq_move)
            gap_past_liq = (bo <= liq_px) if pos.side == 1 else (bo >= liq_px)
            if gap_past_liq:
                net_trade_pnl = -pos.isolated_margin - pos.entry_fee_paid
                last_exit_ts[sym] = ts
                trades_log.append({
                    "symbol": sym,
                    "assetClass": pos.asset_class,
                    "sector": pos.sector,
                    "side": "LONG" if pos.side == 1 else "SHORT",
                    "entryTime": pd.to_datetime(pos.entry_time, unit="ms", utc=True),
                    "exitTime": pd.to_datetime(ts, unit="ms", utc=True),
                    "holdMins": pos.bars_held * 5,
                    "entryZ": round(pos.entry_z, 3),
                    "entryProb": round(pos.entry_prob, 4),
                    "isolatedMargin": round(pos.isolated_margin, 4),
                    "notional": round(pos.notional, 4),
                    "grossRetPct": round(-cfg.isolated_liq_move * 100.0, 4),
                    "netPnlUsd": round(net_trade_pnl, 4),
                    "exitReason": "ISOLATED_LIQ_GAP",
                })
                del positions[sym]
                continue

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
                last_exit_ts[sym] = ts
                reason = "TRAILING_PROFIT_TAKE" if (pos.trailing_active and gross_ret > 0) else "ATR_HARD_STOP"
                trades_log.append({
                    "symbol": sym,
                    "assetClass": pos.asset_class,
                    "sector": pos.sector,
                    "side": "LONG" if pos.side == 1 else "SHORT",
                    "entryTime": pd.to_datetime(pos.entry_time, unit="ms", utc=True),
                    "exitTime": pd.to_datetime(ts, unit="ms", utc=True),
                    "holdMins": pos.bars_held * 5,
                    "entryZ": round(pos.entry_z, 3),
                    "entryProb": round(pos.entry_prob, 4),
                    "isolatedMargin": round(pos.isolated_margin, 4),
                    "notional": round(pos.notional, 4),
                    "grossRetPct": round(gross_ret * 100.0, 4),
                    "netPnlUsd": round(net_trade_pnl, 4),
                    "exitReason": reason,
                })
                del positions[sym]
                continue

            if pos.side == 1:
                pos.peak_price = max(pos.peak_price, bh)
            else:
                pos.peak_price = min(pos.peak_price, bl)

            mfe_pct = pos.side * (pos.peak_price - pos.entry_price) / pos.entry_price
            if not pos.trailing_active and mfe_pct >= pos.act_pct:
                pos.trailing_active = True

            if pos.trailing_active:
                cur_trail = pos.trail_tight_pct if mfe_pct >= 3.5 * pos.watr_eff else pos.trail_base_pct
                be_lock = pos.entry_price * (1.0 + pos.side * (cfg.round_trip_cost * 1.25))
                if pos.side == 1:
                    cand_stop = max(be_lock, pos.peak_price * (1.0 - cur_trail))
                    pos.stop_price = max(pos.stop_price, cand_stop)
                else:
                    cand_stop = min(be_lock, pos.peak_price * (1.0 + cur_trail))
                    pos.stop_price = min(pos.stop_price, cand_stop)

            cur_net = float(r[12]) if pos.side == 1 else float(r[15])
            opp_z = float(r[16]) if pos.side == 1 else float(r[13])
            opp_p = float(r[17]) if pos.side == 1 else float(r[14])

            if not np.isnan(cur_net):
                pos.last_exp_net = cur_net
            else:
                pos.last_exp_net *= 0.98

            if (
                not pos.trailing_active
                and pos.bars_held >= 4
                and not np.isnan(opp_z)
                and opp_z >= adaptive_z_hurdle + 0.30
                and not np.isnan(opp_p)
                and opp_p >= min_prob_hurdle + 0.03
            ):
                pending_exits[sym] = "OPPOSITE_REVERSAL_FLIP"
                continue

            if pos.bars_held >= MAX_HOLD_BARS_5M:
                pending_exits[sym] = "MAX_6H_TIME_CAP"
                continue

            if (pos.bars_held >= 54) and (not pos.trailing_active):
                unr_ret = pos.side * (bc - pos.entry_price) / pos.entry_price
                if unr_ret < -0.0020 and pos.last_exp_net < -0.0005:
                    pending_exits[sym] = "STAGNANT_FREE_SLOT"

        # STEP 4: Mark-to-Market Total Compounded Equity
        locked_val = 0.0
        for sym, pos in positions.items():
            r = rows_by_sym.get(sym)
            px = float(r[6]) if r is not None else pos.entry_price
            unr = pos.notional * pos.side * (px - pos.entry_price) / pos.entry_price
            locked_val += max(0.0, pos.isolated_margin + unr)
        total_equity = free_cash + locked_val
        peak_equity = max(peak_equity, total_equity)

        if idx_t % 3 == 0 or idx_t == len(uniq_ts) - 1:
            equity_curve.append({
                "timestamp": pd.to_datetime(ts, unit="ms", utc=True),
                "equity": total_equity,
                "freeCash": free_cash,
                "openSlots": len(positions),
            })
        if total_equity <= 2.0:
            break

        sizing_equity = total_equity if enable_compounding else min(total_equity, cfg.initial_capital)
        cur_dd = (peak_equity - total_equity) / max(peak_equity, 1e-6)
        dd_scale = 0.65 if cur_dd > (0.18 if aggressive_turbo else 0.10) else 1.00

        # STEP 5: Asymmetric Independent Long / Short Candidate Selection & Rotation
        min_net_dec = min_exp_net_bps * 1e-4
        candidates = []
        for r in snap:
            sym = r[0]
            if not r[7] or sym in positions:
                continue
            if (ts - last_exit_ts.get(sym, 0)) < cooldown_ms:
                continue

            enl, zl, pl = float(r[12]), float(r[13]), float(r[14])
            ens, zs, ps = float(r[15]), float(r[16]), float(r[17])
            ofi3 = float(r[18]) if not np.isnan(r[18]) else 0.0

            # LONG sweet-spot band [2.25, 2.75] (proven OI+Depth washout reversal zone; blocks >2.8 news crashes)
            z_l_min = max(2.25, adaptive_z_hurdle - 0.30)
            ok_l = (
                (not np.isnan(zl))
                and (z_l_min <= zl <= 2.75)
                and (pl >= min_prob_hurdle)
                and (not np.isnan(enl) and enl >= min_net_dec)
                and (ofi3 > -0.28)
            )
            # SHORT overextension exhaustion band [adaptive_z_hurdle, 3.80]
            ok_s = (
                (not np.isnan(zs))
                and (adaptive_z_hurdle <= zs <= 3.80)
                and (ps >= min_prob_hurdle)
                and (not np.isnan(ens) and ens >= min_net_dec)
                and (ofi3 < 0.22)
            )

            if ok_l and (not ok_s or (pl * zl >= ps * zs)):
                side, prob, dir_z, exp_net = 1, pl, zl, enl
            elif ok_s:
                side, prob, dir_z, exp_net = -1, ps, zs, ens
            else:
                continue

            score = (prob ** 2.0) * dir_z * (1.0 + max(0.0, exp_net * 100.0))
            watr_val = float(r[8])
            # Give dynamic ATR stop slightly wider floor (85 bps) on 5m bars so normal wicks don't sweep stops
            sl_d = float(np.clip(max(float(r[9]), 0.0085), 0.0085, cfg.max_stop_pct))
            candidates.append({
                "symbol": sym,
                "asset_class": r[1],
                "sector": r[2],
                "side": side,
                "prob": prob,
                "dir_z": dir_z,
                "exp_net": exp_net,
                "watr_eff": watr_val,
                "sl_pct": sl_d,
                "act_pct": max(float(r[10]), sl_d * 1.06),
                "trail_pct": float(r[11]),
                "score": score,
            })

        if not candidates:
            continue
        candidates.sort(key=lambda x: x["score"], reverse=True)

        sec_side_counts: Dict[Tuple[str, int], int] = {}
        unprotected_eq_net_side = 0
        for sym, pos in positions.items():
            if sym not in pending_exits:
                key = (pos.sector, pos.side)
                sec_side_counts[key] = sec_side_counts.get(key, 0) + 1
                # Positions that have ALREADY activated trailing stop locked profit (>0 floor) -> zero principal risk!
                if pos.asset_class == "US_Equity" and not pos.trailing_active:
                    unprotected_eq_net_side += pos.side

        active_slot_count = len([s for s in positions if s not in pending_exits])
        projected_free_cash = free_cash + sum(
            positions[s].isolated_margin for s in pending_exits if s in positions
        )

        added_this_bar = 0
        for cand in candidates:
            if added_this_bar >= max_new_entries_per_bar:
                break
            sec_key = (cand["sector"], cand["side"])
            if sec_side_counts.get(sec_key, 0) >= max_sector_same_side:
                continue
            if cand["asset_class"] == "US_Equity":
                if abs(unprotected_eq_net_side + cand["side"]) > max_unprotected_eq_net_side:
                    continue

            req_margin = _select_compounding_margin_5m(
                cand["prob"], cand["dir_z"], cand["sl_pct"],
                sizing_equity, dd_scale, cfg, aggressive_turbo=aggressive_turbo,
            )
            if req_margin < 1.5:
                continue

            need_rotation = (active_slot_count >= max_slots) or (projected_free_cash < req_margin * 0.85)
            if need_rotation:
                if not enable_dynamic_rotation:
                    continue
                evictable = []
                for sym, pos in positions.items():
                    if sym in pending_exits or pos.bars_held < 6 or pos.trailing_active:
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
                if weakest_pos.asset_class == "US_Equity" and not weakest_pos.trailing_active:
                    unprotected_eq_net_side -= weakest_pos.side
                projected_free_cash += weakest_pos.isolated_margin
                active_slot_count -= 1

            alloc_margin = min(req_margin, projected_free_cash * 0.96)
            if alloc_margin < 1.5:
                continue

            cand["margin"] = alloc_margin
            pending_entries.append(cand)
            projected_free_cash -= alloc_margin
            active_slot_count += 1
            added_this_bar += 1
            sec_side_counts[sec_key] = sec_side_counts.get(sec_key, 0) + 1
            if cand["asset_class"] == "US_Equity":
                unprotected_eq_net_side += cand["side"]

    eq_df = pd.DataFrame(equity_curve)
    tr_df = pd.DataFrame(trades_log)
    from .backtester import summarize_performance
    summary = summarize_performance(eq_df, tr_df, cfg.initial_capital)
    summary["best3DayBurstPct"] = _compute_best_3d_burst_pct(eq_df)
    return eq_df, tr_df, summary
