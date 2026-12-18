import json
import time
import warnings
from typing import Dict, List, Tuple
import numpy as np
import pandas as pd

from lime_quant.config import QuantConfig
from lime_quant.labeling_5m import MAX_HOLD_BARS_5M
from lime_quant.trainer import run_purged_walk_forward
from lime_quant.trainer_5m import run_purged_walk_forward_5m
from lime_quant.backtester import summarize_performance
from lime_quant.backtester_5m import IsolatedPosition5m, _compute_best_3d_burst_pct
from run_pipeline_v3_turbo import EXPANDED_30_SYMBOLS, run_v3_walk_forward

warnings.filterwarnings("ignore", category=UserWarning)


def build_unified_5m_ensemble_panel(cfg: QuantConfig) -> Tuple[pd.DataFrame, dict]:
    """
    Combines three 100% causal, zero-leakage (6.5-hour embargo) walk-forward specialists
    onto the exact 30-symbol 5-minute execution grid:
      1) Specialist A (5m OI + Full Order-Book Depth Walls): homogeneous Q3-Q4 bookDepth+OI engine.
      2) Specialist B (2-Year External Yahoo Teacher + 30-Symbol Mar-Dec High-Beta Movers):
         captures SNDK, CRCL, CRWV, NBIS, RKLB, BE & deep-history regime turns.
      3) Specialist C (15m 8-Month Macro Cross-Sectional Wave Sniper):
         mapped strictly from 15m bar `T` (closing at `T+15m`) to 5m bar `T+10m` (closing at `T+15m`),
         so execution occurs at `T+15m` OPEN — 100% zero lookahead to the millisecond!
    """
    grid_cache = cfg.data_dir / "ensemble_scored_grid_v4.parquet"
    logs_cache = cfg.data_dir / "ensemble_meta_logs_v4.json"
    if grid_cache.exists() and logs_cache.exists():
        print("=== [1-3/4] Loading Cached 3-Specialist Walk-Forward OOS Grid ===", flush=True)
        return pd.read_parquet(grid_cache), json.loads(logs_cache.read_text(encoding="utf-8"))

    t0 = time.time()
    print("=== [1/4] Running Specialist A: 5m Real OI + Full Order-Book Depth Engine ===", flush=True)
    p_depth = pd.read_parquet(cfg.data_dir / "labeled_panel_5m_oi_depth_v2.parquet")
    sc_a, logs_a = run_purged_walk_forward_5m(p_depth, cfg)
    print(f"  Specialist A ready ({len(logs_a)} folds) in {time.time()-t0:.1f}s", flush=True)

    t1 = time.time()
    print("=== [2/4] Running Specialist B: 2-Yr External Teacher + 30-Symbol High-Beta 5m Engine ===", flush=True)
    p_v3 = pd.read_parquet(cfg.data_dir / "labeled_panel_v3_30sym_mardec_2yr_ext.parquet")
    # Restrict v3 base grid to >= 2026-09-25 for fast OOS merging after full Mar-Dec walk-forward scoring
    sc_b, logs_b = run_v3_walk_forward(p_v3, cfg)
    print(f"  Specialist B ready ({len(logs_b)} folds) in {time.time()-t1:.1f}s", flush=True)

    t2 = time.time()
    print("=== [3/4] Running Specialist C: 15m 8-Month Macro Cross-Sectional Wave Sniper ===", flush=True)
    p_15m = pd.read_parquet(cfg.data_dir / "labeled_panel_cs_wave_v4.parquet")
    sc_c, logs_c = run_purged_walk_forward(p_15m, cfg)
    print(f"  Specialist C ready ({len(logs_c)} folds) in {time.time()-t2:.1f}s", flush=True)

    # Base 5-minute execution grid from Sep 26 -> Dec 17 across all 30 symbols (exact Binance 5m OHLC!)
    sep26_ms = int(pd.Timestamp("2026-09-26", tz="UTC").timestamp() * 1000)
    grid = sc_b[sc_b["open_time"] >= sep26_ms][[
        "open_time", "symbol", "asset_class", "sector",
        "open", "high", "low", "close",
        "is_tradable_event", "wave_atr_pct", "sl_pct_plan", "act_pct_plan", "trail_pct_plan",
        "ofi_3",
        "z_long", "prob_long", "exp_net_long",
        "z_short", "prob_short", "exp_net_short",
    ]].rename(columns={
        "z_long": "zb_l", "prob_long": "pb_l", "exp_net_long": "eb_l",
        "z_short": "zb_s", "prob_short": "pb_s", "exp_net_short": "eb_s",
    }).copy()

    # Merge Specialist A (5m OI + Full BookDepth) at exact same 5m open_time
    sub_a = sc_a[sc_a["open_time"] >= sep26_ms][[
        "open_time", "symbol",
        "z_long", "prob_long", "exp_net_long",
        "z_short", "prob_short", "exp_net_short",
    ]].rename(columns={
        "z_long": "za_l", "prob_long": "pa_l", "exp_net_long": "ea_l",
        "z_short": "za_s", "prob_short": "pa_s", "exp_net_short": "ea_s",
    })
    grid = grid.merge(sub_a, on=["open_time", "symbol"], how="left")

    # Merge Specialist C (15m Macro Wave): 15m bar T closes at T+15m == close of 5m bar T+10m!
    sub_c = sc_c[(sc_c["open_time"] >= sep26_ms) & sc_c["is_tradable_event"]][[
        "open_time", "symbol", "exp_gross_move", "z_sigma", "prob_long", "prob_short",
    ]].copy()
    sub_c["open_time"] = sub_c["open_time"].astype("int64") + np.int64(10 * 60 * 1000)
    sub_c["zc_l"] = sub_c["z_sigma"].astype("float32")
    sub_c["pc_l"] = sub_c["prob_long"].astype("float32")
    sub_c["ec_l"] = (sub_c["exp_gross_move"] - cfg.round_trip_cost).astype("float32")
    sub_c["zc_s"] = (-sub_c["z_sigma"]).astype("float32")
    sub_c["pc_s"] = sub_c["prob_short"].astype("float32")
    sub_c["ec_s"] = (-sub_c["exp_gross_move"] - cfg.round_trip_cost).astype("float32")
    grid = grid.merge(
        sub_c[["open_time", "symbol", "zc_l", "pc_l", "ec_l", "zc_s", "pc_s", "ec_s"]],
        on=["open_time", "symbol"],
        how="left",
    )

    grid = grid.sort_values(["open_time", "symbol"]).reset_index(drop=True)
    meta_logs = {"specialistA_5m_OI_Depth": logs_a, "specialistB_2YrExt_30Sym": logs_b, "specialistC_15m_Wave": logs_c}
    grid.to_parquet(grid_cache, index=False)
    logs_cache.write_text(json.dumps(meta_logs, indent=2, ensure_ascii=False), encoding="utf-8")
    return grid, meta_logs


def simulate_ensemble_20x_isolated(
    grid: pd.DataFrame,
    cfg: QuantConfig,
    start_utc: str = "2026-10-01",
    mode: str = "half_kelly",   # 'balanced', 'half_kelly', 'isolated_kelly_sprint', 'half_kelly_no_comp'
) -> Tuple[pd.DataFrame, pd.DataFrame, dict]:
    start_ms = int(pd.Timestamp(start_utc, tz="UTC").timestamp() * 1000)
    df = grid[grid["open_time"] >= start_ms].sort_values(["open_time", "symbol"]).reset_index(drop=True)

    cols = [
        "symbol", "asset_class", "sector",
        "open", "high", "low", "close",
        "is_tradable_event", "wave_atr_pct", "sl_pct_plan", "act_pct_plan", "trail_pct_plan",
        "ofi_3",
        "za_l", "pa_l", "ea_l", "za_s", "pa_s", "ea_s",
        "zb_l", "pb_l", "eb_l", "zb_s", "pb_s", "eb_s",
        "zc_l", "pc_l", "ec_l", "zc_s", "pc_s", "ec_s",
    ]
    ot = df["open_time"].values
    bounds = np.flatnonzero(np.r_[True, ot[1:] != ot[:-1], True])
    uniq_ts = ot[bounds[:-1]]
    recs = list(zip(*(df[c].values for c in cols)))
    slices = [recs[bounds[i]:bounds[i + 1]] for i in range(len(uniq_ts))]

    enable_comp = (mode != "half_kelly_no_comp")
    eff_mode = "half_kelly" if mode == "half_kelly_no_comp" else mode

    if eff_mode == "isolated_kelly_sprint":
        max_slots = 5
        max_sec_side = 2
        max_unprot_eq_side = 3
    elif eff_mode == "half_kelly":
        max_slots = 6
        max_sec_side = 2
        max_unprot_eq_side = 3
    else:
        max_slots = 8
        max_sec_side = 2
        max_unprot_eq_side = 3

    half_cost = cfg.round_trip_cost * 0.5
    free_cash = float(cfg.initial_capital)
    peak_equity = float(cfg.initial_capital)
    positions: Dict[str, IsolatedPosition5m] = {}
    last_exit_ts: Dict[str, int] = {}
    cooldown_ms = 45 * 60 * 1000

    pending_entries: List[dict] = []
    pending_exits: Dict[str, str] = {}
    trades_log: List[dict] = []
    equity_curve: List[dict] = []

    for idx_t in range(len(uniq_ts)):
        ts = int(uniq_ts[idx_t])
        snap = slices[idx_t]
        rows_by_sym = {r[0]: r for r in snap}

        # STEP 1: Exits at 5m bar OPEN
        if pending_exits:
            for sym, reason in list(pending_exits.items()):
                pos = positions.get(sym)
                r = rows_by_sym.get(sym)
                if pos is None or r is None or np.isnan(r[3]) or r[3] <= 0:
                    continue
                exit_px = float(r[3])
                gross_ret = pos.side * (exit_px - pos.entry_price) / pos.entry_price
                slot_payout = max(0.0, pos.isolated_margin + pos.notional * gross_ret - pos.notional * half_cost)
                net_pnl = (slot_payout - pos.isolated_margin) - pos.entry_fee_paid
                free_cash += slot_payout
                last_exit_ts[sym] = ts
                trades_log.append({
                    "symbol": sym, "assetClass": pos.asset_class, "sector": pos.sector,
                    "side": "LONG" if pos.side == 1 else "SHORT",
                    "entryTime": pd.to_datetime(pos.entry_time, unit="ms", utc=True),
                    "exitTime": pd.to_datetime(ts, unit="ms", utc=True),
                    "holdMins": pos.bars_held * 5, "entryZ": round(pos.entry_z, 3),
                    "entryProb": round(pos.entry_prob, 4), "isolatedMargin": round(pos.isolated_margin, 4),
                    "notional": round(pos.notional, 4), "grossRetPct": round(gross_ret * 100.0, 4),
                    "netPnlUsd": round(net_pnl, 4), "exitReason": reason,
                })
                del positions[sym]
            pending_exits.clear()

        # STEP 2: Entries at 5m bar OPEN
        if pending_entries:
            for req in pending_entries:
                sym = req["symbol"]
                if sym in positions or len(positions) >= max_slots:
                    continue
                r = rows_by_sym.get(sym)
                if r is None or np.isnan(r[3]) or r[3] <= 0:
                    continue
                margin = min(req["margin"], free_cash / (1.0 + cfg.leverage * half_cost))
                if margin < 1.5:
                    continue
                entry_px = float(r[3])
                notional = margin * cfg.leverage
                entry_fee = notional * half_cost
                free_cash -= (margin + entry_fee)
                side = req["side"]
                sl_d = req["sl_pct"]
                positions[sym] = IsolatedPosition5m(
                    symbol=sym, asset_class=req["asset_class"], sector=req["sector"], side=side,
                    entry_time=ts, entry_price=entry_px, isolated_margin=margin, notional=notional,
                    stop_price=entry_px * (1.0 - side * sl_d), peak_price=entry_px,
                    watr_eff=req["watr_eff"], sl_pct_init=sl_d, act_pct=req["act_pct"],
                    trail_base_pct=req["trail_pct"], trail_tight_pct=req["watr_eff"] * cfg.trail_tight_atr_mult,
                    entry_prob=req["prob"], entry_z=req["dir_z"], last_exp_net=req["exp_net"],
                    entry_fee_paid=entry_fee,
                )
            pending_entries.clear()

        # STEP 3: Exact 5-Minute Intra-bar 20x Isolated Liquidation + Hard SL + Chandelier Trailing Runner
        for sym in list(positions.keys()):
            pos = positions[sym]
            r = rows_by_sym.get(sym)
            if r is None:
                continue
            pos.bars_held += 1
            bo, bh, bl, bc = float(r[3]), float(r[4]), float(r[5]), float(r[6])

            liq_px = pos.entry_price * (1.0 - pos.side * cfg.isolated_liq_move)
            if (bo <= liq_px) if pos.side == 1 else (bo >= liq_px):
                last_exit_ts[sym] = ts
                trades_log.append({
                    "symbol": sym, "assetClass": pos.asset_class, "sector": pos.sector,
                    "side": "LONG" if pos.side == 1 else "SHORT",
                    "entryTime": pd.to_datetime(pos.entry_time, unit="ms", utc=True),
                    "exitTime": pd.to_datetime(ts, unit="ms", utc=True),
                    "holdMins": pos.bars_held * 5, "entryZ": round(pos.entry_z, 3),
                    "entryProb": round(pos.entry_prob, 4), "isolatedMargin": round(pos.isolated_margin, 4),
                    "notional": round(pos.notional, 4), "grossRetPct": round(-cfg.isolated_liq_move * 100.0, 4),
                    "netPnlUsd": round(-pos.isolated_margin - pos.entry_fee_paid, 4),
                    "exitReason": "ISOLATED_LIQ_GAP",
                })
                del positions[sym]
                continue

            hit_stop = (bl <= pos.stop_price) if pos.side == 1 else (bh >= pos.stop_price)
            if hit_stop:
                fill_px = min(bo, pos.stop_price) if pos.side == 1 else max(bo, pos.stop_price)
                gross_ret = pos.side * (fill_px - pos.entry_price) / pos.entry_price
                liq_fee = pos.notional * cfg.liq_clearance_fee if gross_ret <= -cfg.isolated_liq_move else 0.0
                slot_payout = max(0.0, pos.isolated_margin + pos.notional * gross_ret - pos.notional * half_cost - liq_fee)
                net_pnl = (slot_payout - pos.isolated_margin) - pos.entry_fee_paid
                free_cash += slot_payout
                last_exit_ts[sym] = ts
                reason = "TRAILING_PROFIT_TAKE" if (pos.trailing_active and gross_ret > 0) else "ATR_HARD_STOP"
                trades_log.append({
                    "symbol": sym, "assetClass": pos.asset_class, "sector": pos.sector,
                    "side": "LONG" if pos.side == 1 else "SHORT",
                    "entryTime": pd.to_datetime(pos.entry_time, unit="ms", utc=True),
                    "exitTime": pd.to_datetime(ts, unit="ms", utc=True),
                    "holdMins": pos.bars_held * 5, "entryZ": round(pos.entry_z, 3),
                    "entryProb": round(pos.entry_prob, 4), "isolatedMargin": round(pos.isolated_margin, 4),
                    "notional": round(pos.notional, 4), "grossRetPct": round(gross_ret * 100.0, 4),
                    "netPnlUsd": round(net_pnl, 4), "exitReason": reason,
                })
                del positions[sym]
                continue

            pos.peak_price = max(pos.peak_price, bh) if pos.side == 1 else min(pos.peak_price, bl)
            mfe_pct = pos.side * (pos.peak_price - pos.entry_price) / pos.entry_price
            if not pos.trailing_active and mfe_pct >= pos.act_pct:
                pos.trailing_active = True
            if pos.trailing_active:
                cur_trail = pos.trail_tight_pct if mfe_pct >= 3.5 * pos.watr_eff else pos.trail_base_pct
                be_lock = pos.entry_price * (1.0 + pos.side * (cfg.round_trip_cost * 1.25))
                if pos.side == 1:
                    pos.stop_price = max(pos.stop_price, max(be_lock, pos.peak_price * (1.0 - cur_trail)))
                else:
                    pos.stop_price = min(pos.stop_price, min(be_lock, pos.peak_price * (1.0 + cur_trail)))

            pos.last_exp_net *= 0.985
            if pos.bars_held >= MAX_HOLD_BARS_5M:
                pending_exits[sym] = "MAX_6H_TIME_CAP"
                continue
            if (pos.bars_held >= 54) and (not pos.trailing_active):
                unr_ret = pos.side * (bc - pos.entry_price) / pos.entry_price
                if unr_ret < -0.0025 and pos.last_exp_net < 0.0002:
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
                "equity": total_equity, "freeCash": free_cash, "openSlots": len(positions),
            })
        if total_equity <= 2.0:
            break

        sizing_equity = total_equity if enable_comp else min(total_equity, cfg.initial_capital)
        cur_dd = (peak_equity - total_equity) / max(peak_equity, 1e-6)
        dd_scale = 0.72 if cur_dd > 0.25 else 1.00

        # STEP 5: Multi-Specialist Signal Synthesis (Strictly Pre-Test Validated Specialists A, B, C)
        candidates = []
        for r in snap:
            sym = r[0]
            if not r[7] or sym in positions or (ts - last_exit_ts.get(sym, 0)) < cooldown_ms:
                continue
            ofi3 = float(r[12]) if not np.isnan(r[12]) else 0.0

            # Specialist A (5m OI + Full BookDepth)
            za_l, pa_l, ea_l, za_s, pa_s, ea_s = float(r[13]), float(r[14]), float(r[15]), float(r[16]), float(r[17]), float(r[18])
            # Specialist B (2-Yr External Teacher + 30-Sym High-Beta 5m)
            zb_l, pb_l, eb_l, zb_s, pb_s, eb_s = float(r[19]), float(r[20]), float(r[21]), float(r[22]), float(r[23]), float(r[24])
            # Specialist C (15m Macro Cross-Sectional Wave Sniper)
            zc_l, pc_l, ec_l, zc_s, pc_s, ec_s = float(r[25]), float(r[26]), float(r[27]), float(r[28]), float(r[29]), float(r[30])

            long_votes = []
            short_votes = []

            if ofi3 > -0.28:
                if (not np.isnan(za_l)) and (2.30 <= za_l <= 2.75) and (pa_l >= 0.50) and (ea_l >= 0.0004):
                    long_votes.append((za_l, pa_l, ea_l, 1.05))
                if (not np.isnan(zb_l)) and (2.30 <= zb_l <= 2.78) and (pb_l >= 0.50) and (eb_l >= 0.0004):
                    long_votes.append((zb_l, pb_l, eb_l, 1.00))
                if (not np.isnan(zc_l)) and (zc_l >= 2.80) and (pc_l >= 0.495) and (ec_l >= 0.0015):
                    long_votes.append((zc_l, pc_l, ec_l, 1.15))

            if ofi3 < 0.22:
                if (not np.isnan(za_s)) and (2.60 <= za_s <= 3.85) and (pa_s >= 0.50) and (ea_s >= 0.0004):
                    short_votes.append((za_s, pa_s, ea_s, 1.10))
                if (not np.isnan(zb_s)) and (2.55 <= zb_s <= 3.85) and (pb_s >= 0.50) and (eb_s >= 0.0004):
                    short_votes.append((zb_s, pb_s, eb_s, 1.00))
                if (not np.isnan(zc_s)) and (zc_s >= 2.80) and (pc_s >= 0.495) and (ec_s >= 0.0015):
                    short_votes.append((zc_s, pc_s, ec_s, 1.15))

            # Conflict veto: never enter if one active specialist votes LONG and another votes SHORT!
            if long_votes and short_votes:
                continue
            elif long_votes:
                side = 1
                best_v = max(long_votes, key=lambda v: v[0] * v[1] * v[3])
                consensus_boost = 1.18 if len(long_votes) >= 2 else 1.00
            elif short_votes:
                side = -1
                best_v = max(short_votes, key=lambda v: v[0] * v[1] * v[3])
                consensus_boost = 1.18 if len(short_votes) >= 2 else 1.00
            else:
                continue

            dir_z, prob, exp_net, w_mult = best_v
            prob_eff = min(0.88, prob * (1.03 if consensus_boost > 1.0 else 1.00))
            watr_val = float(r[8])
            sl_d = float(np.clip(max(float(r[9]), 0.0085), 0.0085, 0.0250))

            candidates.append({
                "symbol": sym, "asset_class": r[1], "sector": r[2], "side": side,
                "prob": prob_eff, "dir_z": dir_z * consensus_boost, "exp_net": exp_net * consensus_boost,
                "watr_eff": watr_val, "sl_pct": sl_d,
                "act_pct": max(float(r[10]), sl_d * 1.06), "trail_pct": float(r[11]),
                "score": (prob_eff ** 2.0) * dir_z * w_mult * consensus_boost,
            })

        if not candidates:
            continue
        candidates.sort(key=lambda x: x["score"], reverse=True)

        sec_counts: Dict[Tuple[str, int], int] = {}
        unprot_eq_side = 0
        for sym, pos in positions.items():
            if sym not in pending_exits:
                sec_counts[(pos.sector, pos.side)] = sec_counts.get((pos.sector, pos.side), 0) + 1
                if pos.asset_class == "US_Equity" and not pos.trailing_active:
                    unprot_eq_side += pos.side

        active_slots = len([s for s in positions if s not in pending_exits])
        proj_cash = free_cash + sum(positions[s].isolated_margin for s in pending_exits if s in positions)

        added = 0
        for cand in candidates:
            if added >= 2:
                break
            sk = (cand["sector"], cand["side"])
            if sec_counts.get(sk, 0) >= max_sec_side:
                continue
            if cand["asset_class"] == "US_Equity" and abs(unprot_eq_side + cand["side"]) > max_unprot_eq_side:
                continue

            dz, sl_d = cand["dir_z"], cand["sl_pct"]
            if eff_mode == "isolated_kelly_sprint":
                # High-conviction Isolated Kelly Sprint (per user's explicit isolated-slot risk tolerance):
                # allocates up to 30%..44% isolated margin per top sniper slot (risking 12%..18% per trade)
                rf = (0.180 if dz >= 2.95 else (0.145 if dz >= 2.70 else 0.115)) * dd_scale
                cap_f = 0.44 if dz >= 2.90 else 0.34
            elif eff_mode == "half_kelly":
                rf = (0.115 if dz >= 2.95 else (0.092 if dz >= 2.70 else 0.072)) * dd_scale
                cap_f = 0.33 if dz >= 2.90 else 0.25
            else:
                rf = (0.052 if dz >= 2.95 else 0.036) * dd_scale
                cap_f = 0.18

            notional_by_r = (sizing_equity * rf) / max(sl_d + cfg.round_trip_cost, 1e-4)
            req_margin = min(notional_by_r / cfg.leverage, sizing_equity * cap_f)
            if req_margin < 1.5:
                continue

            if (active_slots >= max_slots) or (proj_cash < req_margin * 0.80):
                evict = []
                for sym, pos in positions.items():
                    if sym in pending_exits or pos.bars_held < 6 or pos.trailing_active:
                        continue
                    r_o = rows_by_sym.get(sym)
                    px_n = float(r_o[6]) if r_o is not None else pos.entry_price
                    if pos.side * (px_n - pos.entry_price) / pos.entry_price > pos.act_pct * 0.50:
                        continue
                    evict.append((pos.last_exp_net, sym, pos))
                if not evict:
                    continue
                evict.sort(key=lambda x: x[0])
                w_net, w_sym, w_pos = evict[0]
                if (cand["exp_net"] - w_net) < cfg.rotation_edge_hurdle:
                    continue
                pending_exits[w_sym] = "ROTATION_REPLACE_WEAK"
                ok_old = (w_pos.sector, w_pos.side)
                sec_counts[ok_old] = max(0, sec_counts.get(ok_old, 1) - 1)
                if w_pos.asset_class == "US_Equity" and not w_pos.trailing_active:
                    unprot_eq_side -= w_pos.side
                proj_cash += w_pos.isolated_margin
                active_slots -= 1

            alloc = min(req_margin, proj_cash * 0.96)
            if alloc < 1.5:
                continue
            cand["margin"] = alloc
            pending_entries.append(cand)
            proj_cash -= alloc
            active_slots += 1
            added += 1
            sec_counts[sk] = sec_counts.get(sk, 0) + 1
            if cand["asset_class"] == "US_Equity":
                unprot_eq_side += cand["side"]

    eq_df = pd.DataFrame(equity_curve)
    tr_df = pd.DataFrame(trades_log)
    summary = summarize_performance(eq_df, tr_df, cfg.initial_capital)
    summary["best3DayBurstPct"] = _compute_best_3d_burst_pct(eq_df)
    return eq_df, tr_df, summary


def main():
    t0 = time.time()
    cfg = QuantConfig()
    grid, meta_logs = build_unified_5m_ensemble_panel(cfg)

    print("\n=== [4/4] Simulating 20x Isolated-Margin Multi-Engine Kelly Compounding (Oct 1 - Dec 17 Pure OOS, Cost=0.15%) ===", flush=True)
    eq_bal, tr_bal, sum_bal = simulate_ensemble_20x_isolated(grid, cfg, mode="balanced")
    eq_hk, tr_hk, sum_hk = simulate_ensemble_20x_isolated(grid, cfg, mode="half_kelly")
    eq_nc, tr_nc, sum_nc = simulate_ensemble_20x_isolated(grid, cfg, mode="half_kelly_no_comp")
    eq_sp, tr_sp, sum_sp = simulate_ensemble_20x_isolated(grid, cfg, mode="isolated_kelly_sprint")

    print("\n--- A. Balanced 20x Isolated Compounding (Multi-Source 30-Symbol Ensemble) ---", flush=True)
    print(json.dumps(sum_bal, indent=2, ensure_ascii=False), flush=True)

    print("\n--- B. Half-Kelly 20x Isolated Compounding (Multi-Source 30-Symbol Ensemble) ---", flush=True)
    print(json.dumps(sum_hk, indent=2, ensure_ascii=False), flush=True)

    print("\n--- C. Non-Compounding Control (Same Half-Kelly Signals, Fixed 100U Base) ---", flush=True)
    print(json.dumps(sum_nc, indent=2, ensure_ascii=False), flush=True)

    print("\n--- D. Max-Conviction Isolated Kelly Sprint (20x Isolated Slot-Capped Full Firepower) ---", flush=True)
    print(json.dumps(sum_sp, indent=2, ensure_ascii=False), flush=True)

    eq_hk.to_csv(cfg.output_dir / "equity_curve_v4_half_kelly_oos.csv", index=False)
    tr_hk.to_csv(cfg.output_dir / "trades_v4_half_kelly_oos.csv", index=False)
    eq_sp.to_csv(cfg.output_dir / "equity_curve_v4_kelly_sprint_oos.csv", index=False)
    tr_sp.to_csv(cfg.output_dir / "trades_v4_kelly_sprint_oos.csv", index=False)

    report = {
        "elapsedSeconds": round(time.time() - t0, 1),
        "universeCount": len(EXPANDED_30_SYMBOLS),
        "symbols": EXPANDED_30_SYMBOLS,
        "architecture": [
            "Specialist A: 5m Real Open Interest + Full Order-Book Depth Walls (6.5h Embargo)",
            "Specialist B: 2-Year External Yahoo Intraday Pre-March Teacher + 30-Symbol High-Beta 5m (6.5h Embargo)",
            "Specialist C: 15m 8-Month Cross-Sectional Macro Wave Sniper mapped causally to T+15m Open (6.5h Embargo)",
        ],
        "strictRoundTripCostPct": 0.15,
        "leverage": 20.0,
        "marginMode": "ISOLATED",
        "oosBalancedCompounding": sum_bal,
        "oosHalfKellyCompounding": sum_hk,
        "oosHalfKellyNoCompoundingControl": sum_nc,
        "oosIsolatedKellySprint": sum_sp,
        "specialistWalkForwardFolds": meta_logs,
    }
    (cfg.output_dir / "backtest_report_v4_ensemble.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"\nSaved complete v4 Ensemble Multi-Source Report to {cfg.output_dir} in {time.time()-t0:.1f}s!", flush=True)


if __name__ == "__main__":
    main()
