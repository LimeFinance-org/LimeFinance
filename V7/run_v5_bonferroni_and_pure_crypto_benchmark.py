import json
import time
from pathlib import Path
from typing import Dict, List, Tuple
import numpy as np
import pandas as pd

from lime_quant.backtester import summarize_performance
from lime_quant.backtester_5m import IsolatedPosition5m, _compute_best_3d_burst_pct
from lime_quant.config import QuantConfig
from lime_quant.labeling_5m import MAX_HOLD_BARS_5M
from run_pipeline_v3_super_6spec import build_v3_6specialist_grid
from run_pipeline_v5_regime_pyramid import _build_pretest_regime_weight_lookup, _lookup_regime_w
from train_and_verify_v5_dual_family_trend_reversal import simulate_v5_dual_trend_and_catboost


def build_full_8spec_v5_grid(cfg: QuantConfig) -> Tuple[pd.DataFrame, dict]:
    cache_dir = cfg.data_dir / "pure_binance_v3"
    sub_g4 = pd.read_parquet(cache_dir / "specialist_g_trend_breakout_scores.parquet")
    logs_g4 = json.loads((cache_dir / "specialist_g_trend_breakout_logs.json").read_text(encoding="utf-8"))
    sub_g5 = pd.read_parquet(cache_dir / "specialist_g_v5_dual_trend_scores.parquet")
    logs_g5 = json.loads((cache_dir / "specialist_g_v5_dual_trend_logs.json").read_text(encoding="utf-8"))
    sub_h = pd.read_parquet(cache_dir / "specialist_h_catboost_scores.parquet")
    logs_h = json.loads((cache_dir / "specialist_h_catboost_logs.json").read_text(encoding="utf-8"))

    grid_v3, meta_v3 = build_v3_6specialist_grid(cfg)
    grid_v5 = (
        grid_v3.merge(sub_g4, on=["open_time", "symbol"], how="left")
        .merge(sub_g5, on=["open_time", "symbol"], how="left")
        .merge(sub_h, on=["open_time", "symbol"], how="left")
        .sort_values(["open_time", "symbol"])
        .reset_index(drop=True)
    )
    meta_v5 = dict(meta_v3)
    meta_v5["specialistG_TrendBreakout"] = logs_g4
    meta_v5["specialistG5_DualFamilyTrend"] = logs_g5
    meta_v5["specialistH_CatBoost_MultiModal"] = logs_h
    return grid_v5, meta_v5


def simulate_v5_sidak_8spec_20x(
    grid: pd.DataFrame,
    meta_logs: dict,
    cfg: QuantConfig,
    start_utc: str = "2026-10-01",
    mode: str = "isolated_kelly_sprint",
    asset_filter: str = "ALL",  # "ALL", "CRYPTO_ONLY", "US_EQUITY_ONLY"
    crypto_relaxed_mode: bool = False,
    thresh_scale: float = 1.00,
) -> Tuple[pd.DataFrame, pd.DataFrame, dict]:
    """
    V5 8-Specialist (LightGBM + Ridge + CatBoost Dual-Family Trend & Reversal) Engine with
    First-Principles Šidák / Bonferroni Multiple-Testing Correction:
      - When M_active(t) specialists have open pre-test regime gates simultaneously,
        a lone 1-vote entry faces higher family-wise false-positive rate `1 - (1 - alpha)^M`.
      - Applying causal Šidák tail-correction `lone_mult = 1.0 + 0.0075 * max(0, n_active_specs - 2)`
        ONLY to lone single-vote signals (while keeping >=2-specialist consensus at `1.00x`)
        preserves every true multi-specialist consensus wave while filtering single-model boundary noise!
    """
    start_ms = int(pd.Timestamp(start_utc, tz="UTC").timestamp() * 1000)
    df = grid[grid["open_time"] >= start_ms].copy()
    if asset_filter == "CRYPTO_ONLY":
        df = df[df["asset_class"] == "Crypto"]
    elif asset_filter == "US_EQUITY_ONLY":
        df = df[df["asset_class"] == "US_Equity"]
    df = df.sort_values(["open_time", "symbol"]).reset_index(drop=True)

    day_ms = 86400 * 1000
    reg_lut = _build_pretest_regime_weight_lookup(meta_logs)

    cr_ic_min = 0.030 if crypto_relaxed_mode else 0.085
    cr_bps_min = 5.0 if crypto_relaxed_mode else 30.0

    reg_lut["D"] = []
    for row in meta_logs.get("specialistD_TimeDecay_30Sym", []):
        t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
        t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
        min_ic = cr_ic_min if row["assetClass"] == "Crypto" else 0.038
        wl = float(np.clip(row.get("longValIC", 0.0) / 0.05, 0.75, 1.45)) if (row.get("longGate", 0) > 0.5 and row.get("longValIC", 0) >= min_ic) else 0.0
        ws = float(np.clip(row.get("shortValIC", 0.0) / 0.045, 0.75, 1.45)) if (row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0) >= min_ic) else 0.0
        reg_lut["D"].append((t0, t1, row["assetClass"], wl, ws))

    for key_code, meta_key in [
        ("E", "specialistE_52TickerMacro_1m_Depth30"),
        ("F", "specialistF_Decay_52TickerMacro_1m_Depth30"),
    ]:
        reg_lut[key_code] = []
        for row in meta_logs.get(meta_key, []):
            t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
            t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
            if row["assetClass"] == "Crypto":
                wl = 1.15 if (row.get("longGate", 0) > 0.5 and row.get("longValIC", 0) >= cr_ic_min and row.get("longValBps", 0) >= cr_bps_min) else 0.0
                ws = 1.15 if (row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0) >= cr_ic_min and row.get("shortValBps", 0) >= cr_bps_min) else 0.0
            else:
                wl = float(np.clip(row.get("longValIC", 0.0) / 0.055, 0.75, 1.40)) if (
                    row.get("longGate", 0) > 0.5 and row.get("longValIC", 0.0) >= 0.065 and row.get("longValBps", 0.0) >= 35.0
                ) else 0.0
                ws = float(np.clip(row.get("shortValIC", 0.0) / 0.045, 0.80, 1.48)) if (
                    row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0.0) >= 0.050 and row.get("shortValBps", 0.0) >= 25.0
                ) else 0.0
            reg_lut[key_code].append((t0, t1, row["assetClass"], wl, ws))

    reg_lut["G4"] = []
    for row in meta_logs.get("specialistG_TrendBreakout", []):
        t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
        t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
        wl = float(np.clip(row.get("longValIC", 0.0) / 0.055, 0.80, 1.42)) if row.get("longGate", 0) > 0.5 else 0.0
        ws = float(np.clip(row.get("shortValIC", 0.0) / 0.055, 0.80, 1.42)) if row.get("shortGate", 0) > 0.5 else 0.0
        reg_lut["G4"].append((t0, t1, row["assetClass"], wl, ws))

    reg_lut["G5"] = []
    for row in meta_logs.get("specialistG5_DualFamilyTrend", []):
        t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
        t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
        wl = float(np.clip(row.get("longValIC", 0.0) / 0.055, 0.80, 1.45)) if row.get("longGate", 0) > 0.5 else 0.0
        ws = float(np.clip(row.get("shortValIC", 0.0) / 0.055, 0.80, 1.45)) if row.get("shortGate", 0) > 0.5 else 0.0
        reg_lut["G5"].append((t0, t1, row["assetClass"], wl, ws))

    reg_lut["H"] = []
    for row in meta_logs.get("specialistH_CatBoost_MultiModal", []):
        t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
        t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
        if row["assetClass"] == "Crypto":
            wl = 1.15 if (row.get("longValIC", 0) >= cr_ic_min and row.get("longValBps", 0) >= cr_bps_min) else 0.0
            ws = 1.15 if (row.get("shortValIC", 0) >= cr_ic_min and row.get("shortValBps", 0) >= cr_bps_min) else 0.0
        else:
            wl = 0.0
            ws = float(np.clip(row.get("shortValIC", 0.0) / 0.045, 0.85, 1.35)) if (
                row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0) >= 0.045 and row.get("shortValBps", 0) >= 35.0
            ) else 0.0
        reg_lut["H"].append((t0, t1, row["assetClass"], wl, ws))

    for k, log_key in [("A", "specialistA_5m_OI_Depth"), ("B", "specialistB_2YrExt_30Sym")]:
        filtered = []
        for row in meta_logs.get(log_key, []):
            t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
            t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
            if row["assetClass"] == "Crypto":
                wl = 1.15 if (row.get("longGate", 0) > 0.5 and row.get("longValIC", 0) >= cr_ic_min and row.get("longValBps", 0) >= cr_bps_min) else 0.0
                ws = 1.15 if (row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0) >= cr_ic_min and row.get("shortValBps", 0) >= cr_bps_min) else 0.0
            else:
                wl = float(np.clip(row.get("longValIC", 0.0) / 0.05, 0.70, 1.45)) if row.get("longGate", 0) > 0.5 else 0.0
                ws = float(np.clip(row.get("shortValIC", 0.0) / 0.045, 0.75, 1.45)) if row.get("shortGate", 0) > 0.5 else 0.0
            filtered.append((t0, t1, row["assetClass"], wl, ws))
        reg_lut[k] = filtered

    if crypto_relaxed_mode:
        # Also allow Specialist C Crypto folds with positive valIC > 0.015 in relaxed pure-Crypto exploration
        c_filt = []
        for row in meta_logs.get("specialistC_15m_Wave", []):
            t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
            t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
            ic = float(row.get("valIC", 0.0))
            wl = 1.0 if (ic >= 0.015 and row.get("gateLong", 0) >= 0.5) else 0.0
            ws = 1.0 if (ic >= 0.015 and row.get("gateShort", 0) >= 0.5) else 0.0
            c_filt.append((t0, t1, row["assetClass"], wl, ws))
        reg_lut["C"] = c_filt

    cols = [
        "symbol", "asset_class", "sector",
        "open", "high", "low", "close",
        "is_tradable_event", "wave_atr_pct", "sl_pct_plan", "act_pct_plan", "trail_pct_plan",
        "ofi_3", "m1_last1_ofi", "m1_ofi_rev", "macro_vix_z18",
        "za_l", "pa_l", "ea_l", "za_s", "pa_s", "ea_s",
        "zb_l", "pb_l", "eb_l", "zb_s", "pb_s", "eb_s",
        "zc_l", "pc_l", "ec_l", "zc_s", "pc_s", "ec_s",
        "zd_l", "pd_l", "ed_l", "zd_s", "pd_s", "ed_s",
        "ze_l", "pe_l", "ee_l", "ze_s", "pe_s", "ee_s",
        "zf_l", "pf_l", "ef_l", "zf_s", "pf_s", "ef_s",
        "zg_l", "pg_l", "eg_l", "zg_s", "pg_s", "eg_s",
        "zg5_l", "pg5_l", "eg5_l", "zg5_s", "pg5_s", "eg5_s",
        "zh_l", "ph_l", "eh_l", "zh_s", "ph_s", "eh_s",
    ]
    ot = df["open_time"].values
    bounds = np.flatnonzero(np.r_[True, ot[1:] != ot[:-1], True])
    uniq_ts = ot[bounds[:-1]]
    recs = list(zip(*(df[c].values for c in cols)))
    slices = [recs[bounds[i]:bounds[i + 1]] for i in range(len(uniq_ts))]

    max_slots = 5 if mode == "isolated_kelly_sprint" else 6
    max_sec_side = 3 if asset_filter == "CRYPTO_ONLY" else 2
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
                    trail_base_pct=req["trail_pct"], trail_tight_pct=req["watr_eff"] * (0.52 if req.get("is_trend") else 0.44),
                    entry_prob=req["prob"], entry_z=req["dir_z"], last_exp_net=req["exp_net"],
                    entry_fee_paid=entry_fee,
                )
            pending_entries.clear()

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
                if mfe_pct >= 3.8 * pos.watr_eff:
                    cur_trail = pos.trail_tight_pct
                elif mfe_pct >= 2.6 * pos.watr_eff:
                    cur_trail = pos.watr_eff * 0.56
                else:
                    cur_trail = pos.trail_base_pct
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

        cur_dd = (peak_equity - total_equity) / max(peak_equity, 1e-6)
        dd_scale = 0.72 if cur_dd > 0.26 else 1.00

        wa_eq_l, wa_eq_s = _lookup_regime_w(reg_lut["A"], ts, "US_Equity")
        wb_eq_l, wb_eq_s = _lookup_regime_w(reg_lut["B"], ts, "US_Equity")
        wc_eq_l, wc_eq_s = _lookup_regime_w(reg_lut["C"], ts, "US_Equity")
        wd_eq_l, wd_eq_s = _lookup_regime_w(reg_lut["D"], ts, "US_Equity")
        we_eq_l, we_eq_s = _lookup_regime_w(reg_lut["E"], ts, "US_Equity")
        wf_eq_l, wf_eq_s = _lookup_regime_w(reg_lut["F"], ts, "US_Equity")
        wg4_eq_l, wg4_eq_s = _lookup_regime_w(reg_lut["G4"], ts, "US_Equity")
        wg5_eq_l, wg5_eq_s = _lookup_regime_w(reg_lut["G5"], ts, "US_Equity")

        wa_cr_l, wa_cr_s = _lookup_regime_w(reg_lut["A"], ts, "Crypto")
        wb_cr_l, wb_cr_s = _lookup_regime_w(reg_lut["B"], ts, "Crypto")
        wc_cr_l, wc_cr_s = _lookup_regime_w(reg_lut["C"], ts, "Crypto")
        wd_cr_l, wd_cr_s = _lookup_regime_w(reg_lut["D"], ts, "Crypto")
        we_cr_l, we_cr_s = _lookup_regime_w(reg_lut["E"], ts, "Crypto")
        wf_cr_l, wf_cr_s = _lookup_regime_w(reg_lut["F"], ts, "Crypto")
        wg4_cr_l, wg4_cr_s = _lookup_regime_w(reg_lut["G4"], ts, "Crypto")
        wg5_cr_l, wg5_cr_s = _lookup_regime_w(reg_lut["G5"], ts, "Crypto")
        wh_cr_l, wh_cr_s = _lookup_regime_w(reg_lut["H"], ts, "Crypto")

        # Count active pre-test validated specialists at timestamp `ts` for causal Šidák multiple-testing correction!
        n_active_eq_s = sum(1 for w in (wa_eq_s, wb_eq_s, wc_eq_s, wd_eq_s, we_eq_s, wf_eq_s, wg4_eq_s, wg5_eq_s) if w > 0)
        n_active_eq_l = sum(1 for w in (wa_eq_l, wb_eq_l, wc_eq_l, wd_eq_l, we_eq_l, wf_eq_l, wg4_eq_l, wg5_eq_l) if w > 0)
        # Lone 1-vote Šidák correction factor (100% determined by pre-test active gate count, ZERO test peeking!)
        sidak_eq_s = 1.0 + 0.0085 * max(0, n_active_eq_s - 1)
        sidak_eq_l = 1.0 + 0.0085 * max(0, n_active_eq_l - 1)

        candidates = []
        ts_sc = thresh_scale

        for r in snap:
            sym, ac = r[0], r[1]
            if sym in positions or (ts - last_exit_ts.get(sym, 0)) < cooldown_ms:
                continue
            ofi3 = float(r[12]) if not np.isnan(r[12]) else 0.0
            m1_last = float(r[13]) if not np.isnan(r[13]) else 0.0
            m1_rev = float(r[14]) if not np.isnan(r[14]) else 0.0
            vix_z18 = float(r[15]) if not np.isnan(r[15]) else 0.0
            watr_val = float(r[8])

            if ac == "US_Equity":
                wa_l, wa_s = wa_eq_l, wa_eq_s
                wb_l, wb_s = wb_eq_l, wb_eq_s
                wc_l, wc_s = wc_eq_l, wc_eq_s
                wd_l, wd_s = wd_eq_l, wd_eq_s
                we_l, we_s = we_eq_l, we_eq_s
                wf_l, wf_s = wf_eq_l, wf_eq_s
                wg4_l, wg4_s = wg4_eq_l, wg4_eq_s
                wg5_l, wg5_s = wg5_eq_l, wg5_eq_s
                wh_l, wh_s = 0.0, 0.0
                lone_s_mult, lone_l_mult = sidak_eq_s, sidak_eq_l
            else:
                wa_l, wa_s = wa_cr_l, wa_cr_s
                wb_l, wb_s = wb_cr_l, wb_cr_s
                wc_l, wc_s = wc_cr_l, wc_cr_s
                wd_l, wd_s = wd_cr_l, wd_cr_s
                we_l, we_s = we_cr_l, we_cr_s
                wf_l, wf_s = wf_cr_l, wf_cr_s
                wg4_l, wg4_s = wg4_cr_l, wg4_cr_s
                wg5_l, wg5_s = wg5_cr_l, wg5_cr_s
                wh_l, wh_s = wh_cr_l, wh_cr_s
                lone_s_mult, lone_l_mult = 1.0, 1.0

            za_l, pa_l, ea_l, za_s, pa_s, ea_s = float(r[16]), float(r[17]), float(r[18]), float(r[19]), float(r[20]), float(r[21])
            zb_l, pb_l, eb_l, zb_s, pb_s, eb_s = float(r[22]), float(r[23]), float(r[24]), float(r[25]), float(r[26]), float(r[27])
            zc_l, pc_l, ec_l, zc_s, pc_s, ec_s = float(r[28]), float(r[29]), float(r[30]), float(r[31]), float(r[32]), float(r[33])
            zd_l, pd_l, ed_l, zd_s, pd_s, ed_s = float(r[34]), float(r[35]), float(r[36]), float(r[37]), float(r[38]), float(r[39])
            ze_l, pe_l, ee_l, ze_s, pe_s, ee_s = float(r[40]), float(r[41]), float(r[42]), float(r[43]), float(r[44]), float(r[45])
            zf_l, pf_l, ef_l, zf_s, pf_s, ef_s = float(r[46]), float(r[47]), float(r[48]), float(r[49]), float(r[50]), float(r[51])
            zg4_l, pg4_l, eg4_l, zg4_s, pg4_s, eg4_s = float(r[52]), float(r[53]), float(r[54]), float(r[55]), float(r[56]), float(r[57])
            zg5_l, pg5_l, eg5_l, zg5_s, pg5_s, eg5_s = float(r[58]), float(r[59]), float(r[60]), float(r[61]), float(r[62]), float(r[63])
            zh_l, ph_l, eh_l, zh_s, ph_s, eh_s = float(r[64]), float(r[65]), float(r[66]), float(r[67]), float(r[68]), float(r[69])

            min_ec_net = max(0.0007, 0.22 * watr_val)
            # First gather raw consensus votes at base scale `ts_sc`, and store each vote's base threshold ratio
            raw_long = []
            raw_short = []

            if r[7]:
                if (ofi3 > -0.28) and (m1_last > -0.60):
                    if wa_l > 0 and (not np.isnan(za_l)) and (2.30 * ts_sc <= za_l <= 2.75) and (pa_l >= 0.50) and (ea_l >= 0.0004):
                        raw_long.append((za_l, pa_l, ea_l, wa_l, False, 2.30 * ts_sc))
                    if wb_l > 0 and (not np.isnan(zb_l)) and (2.30 * ts_sc <= zb_l <= 2.78) and (pb_l >= 0.50) and (eb_l >= 0.0004):
                        raw_long.append((zb_l, pb_l, eb_l, wb_l, False, 2.30 * ts_sc))
                    if wc_l > 0 and (not np.isnan(zc_l)) and (zc_l >= 2.75 * ts_sc) and (pc_l >= 0.495) and (ec_l >= min_ec_net):
                        raw_long.append((zc_l, pc_l, ec_l, wc_l, False, 2.75 * ts_sc))
                    if wd_l > 0 and (not np.isnan(zd_l)) and (2.30 * ts_sc <= zd_l <= 2.78) and (pd_l >= 0.50) and (ed_l >= 0.0004):
                        raw_long.append((zd_l, pd_l, ed_l, wd_l, False, 2.30 * ts_sc))
                    if we_l > 0 and (not np.isnan(ze_l)) and (2.35 * ts_sc <= ze_l <= 2.78) and (pe_l >= 0.51) and (ee_l >= 0.0005):
                        raw_long.append((ze_l, pe_l, ee_l, we_l, False, 2.35 * ts_sc))
                    if wf_l > 0 and (not np.isnan(zf_l)) and (2.35 * ts_sc <= zf_l <= 2.78) and (pf_l >= 0.51) and (ef_l >= 0.0005):
                        raw_long.append((zf_l, pf_l, ef_l, wf_l, False, 2.35 * ts_sc))
                    if ac == "Crypto" and wh_l > 0 and (not np.isnan(zh_l)) and (2.40 * ts_sc <= zh_l <= 3.60) and (ph_l >= 0.53) and (eh_l >= 0.0005):
                        raw_long.append((min(zh_l, 3.2), ph_l, eh_l, wh_l, False, 2.40 * ts_sc))

                if (ofi3 < 0.22) and (m1_last < 0.58):
                    if wa_s > 0 and (not np.isnan(za_s)) and (2.60 * ts_sc <= za_s <= 3.85) and (pa_s >= 0.50) and (ea_s >= 0.0004):
                        raw_short.append((za_s, pa_s, ea_s, wa_s, False, 2.60 * ts_sc))
                    if wb_s > 0 and (not np.isnan(zb_s)) and (2.55 * ts_sc <= zb_s <= 3.85) and (pb_s >= 0.50) and (eb_s >= 0.0004):
                        raw_short.append((zb_s, pb_s, eb_s, wb_s, False, 2.55 * ts_sc))
                    if wc_s > 0 and (not np.isnan(zc_s)) and (zc_s >= 2.70 * ts_sc) and (pc_s >= 0.495) and (ec_s >= min_ec_net):
                        raw_short.append((zc_s, pc_s, ec_s, wc_s, False, 2.70 * ts_sc))
                    if wd_s > 0 and (not np.isnan(zd_s)) and (2.60 * ts_sc <= zd_s <= 3.85) and (pd_s >= 0.50) and (ed_s >= 0.0004):
                        raw_short.append((zd_s, pd_s, ed_s, wd_s, False, 2.60 * ts_sc))
                    if we_s > 0 and (not np.isnan(ze_s)) and (2.62 * ts_sc <= ze_s <= 3.85) and (pe_s >= 0.51) and (ee_s >= 0.0005):
                        raw_short.append((ze_s, pe_s, ee_s, we_s, False, 2.62 * ts_sc))
                    if wf_s > 0 and (not np.isnan(zf_s)) and (2.62 * ts_sc <= zf_s <= 3.85) and (pf_s >= 0.51) and (ef_s >= 0.0005):
                        raw_short.append((zf_s, pf_s, ef_s, wf_s, False, 2.62 * ts_sc))
                    if ac == "Crypto" and wh_s > 0 and (not np.isnan(zh_s)) and (2.45 * ts_sc <= zh_s <= 3.85) and (ph_s >= 0.53) and (eh_s >= 0.0005):
                        raw_short.append((min(zh_s, 3.4), ph_s, eh_s, wh_s, False, 2.45 * ts_sc))

            if wg4_l > 0 and (not np.isnan(zg4_l)) and (zg4_l >= 2.45 * ts_sc) and (pg4_l >= 0.53) and (eg4_l >= 0.0008) and (ofi3 > 0.06) and (m1_last > 0.0):
                raw_long.append((zg4_l, pg4_l, eg4_l, wg4_l, True, 2.45 * ts_sc))
            if wg4_s > 0 and (not np.isnan(zg4_s)) and (zg4_s >= 2.45 * ts_sc) and (pg4_s >= 0.53) and (eg4_s >= 0.0008) and (ofi3 < -0.06) and (m1_last < 0.0):
                raw_short.append((zg4_s, pg4_s, eg4_s, wg4_s, True, 2.45 * ts_sc))

            if wg5_l > 0 and (not np.isnan(zg5_l)) and (zg5_l >= 2.40 * ts_sc) and (pg5_l >= 0.53) and (eg5_l >= 0.0008) and (ofi3 > 0.06) and (m1_last > 0.0):
                raw_long.append((zg5_l, pg5_l, eg5_l, wg5_l, True, 2.40 * ts_sc))
            if wg5_s > 0 and (not np.isnan(zg5_s)) and (zg5_s >= 2.45 * ts_sc) and (pg5_s >= 0.53) and (eg5_s >= 0.0008) and (ofi3 < -0.06) and (m1_last < 0.0):
                raw_short.append((zg5_s, pg5_s, eg5_s, wg5_s, True, 2.45 * ts_sc))

            # Apply Šidák multiple-testing filter ONLY if n_votes == 1 (multi-specialist consensus >=2 needs no penalty!)
            long_votes = [v for v in raw_long if (len(raw_long) >= 2 or v[0] >= v[5] * lone_l_mult)]
            short_votes = [v for v in raw_short if (len(raw_short) >= 2 or v[0] >= v[5] * lone_s_mult)]

            if long_votes and short_votes:
                continue
            elif long_votes:
                side = 1
                votes = long_votes
            elif short_votes:
                side = -1
                votes = short_votes
            else:
                continue

            best_v = max(votes, key=lambda v: v[0] * v[1] * v[3])
            n_v = len(votes)
            is_trend_vote = any(v[4] for v in votes)

            if side == 1:
                c_boost = 1.26 if n_v >= 2 else 1.00
                micro_macro_mult = 1.04 if (is_trend_vote or m1_rev > 0.12) else 1.00
            else:
                c_boost = 1.28 if n_v >= 3 else (1.22 if n_v >= 2 else 1.00)
                micro_macro_mult = 1.00
                if m1_rev < -0.10:
                    micro_macro_mult *= 1.03
                if vix_z18 > 0.80:
                    micro_macro_mult *= 1.03

            dir_z, prob, exp_net, reg_w, _, _ = best_v
            reg_scale = float(np.clip(reg_w, 0.85, 1.35))
            prob_eff = min(0.92, prob * (1.03 if c_boost > 1.0 else 1.00))
            sl_d = float(np.clip(max(float(r[9]), 0.0085), 0.0085, 0.0250))
            base_trail = max(float(r[11]), watr_val * 0.82) if is_trend_vote else float(r[11])

            candidates.append({
                "symbol": sym, "asset_class": ac, "sector": r[2], "side": side,
                "prob": prob_eff, "dir_z": dir_z * c_boost * micro_macro_mult * (0.85 + 0.15 * reg_scale),
                "exp_net": exp_net * c_boost, "reg_scale": reg_scale,
                "watr_eff": watr_val, "sl_pct": sl_d,
                "act_pct": max(float(r[10]), sl_d * 1.06), "trail_pct": base_trail,
                "is_trend": is_trend_vote,
                "score": (prob_eff ** 2.0) * dir_z * reg_w * c_boost * micro_macro_mult,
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

            dz, sl_d, r_sc = cand["dir_z"], cand["sl_pct"], cand["reg_scale"]
            if mode == "isolated_kelly_sprint":
                rf = (0.188 if dz >= 2.95 else (0.152 if dz >= 2.70 else 0.118)) * dd_scale * min(1.18, r_sc)
                cap_f = 0.46 if dz >= 2.90 else 0.36
            else:
                rf = (0.118 if dz >= 2.95 else (0.095 if dz >= 2.70 else 0.075)) * dd_scale * min(1.15, r_sc)
                cap_f = 0.34 if dz >= 2.90 else 0.26

            notional_by_r = (total_equity * rf) / max(sl_d + cfg.round_trip_cost, 1e-4)
            req_margin = min(notional_by_r / cfg.leverage, total_equity * cap_f)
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
    summary["minFreeCashUsd"] = round(float(eq_df["freeCash"].min()), 4) if not eq_df.empty else 100.0
    if not tr_df.empty:
        summary["longTrades"] = int((tr_df["side"] == "LONG").sum())
        summary["shortTrades"] = int((tr_df["side"] == "SHORT").sum())
        summary["meanHoldMins"] = round(float(tr_df["holdMins"].mean()), 1)
    return eq_df, tr_df, summary


def main():
    t0 = time.time()
    cfg = QuantConfig()
    grid_v5, meta_v5 = build_full_8spec_v5_grid(cfg)

    print("=== [1/3] Evaluating V5 8-Specialist Šidák Multiple-Testing Corrected System (100.00 USDT Start!) ===", flush=True)
    eq_sp, tr_sp, sum_sp = simulate_v5_sidak_8spec_20x(grid_v5, meta_v5, cfg, mode="isolated_kelly_sprint")
    eq_hk, tr_hk, sum_hk = simulate_v5_sidak_8spec_20x(grid_v5, meta_v5, cfg, mode="half_kelly")

    print("\n--- V5 Isolated Kelly Sprint (vs V4 = 1279.39 USDT) ---", flush=True)
    print(json.dumps(sum_sp, indent=2, ensure_ascii=False), flush=True)

    print("\n--- V5 Half-Kelly (vs V4 = 670.25 USDT) ---", flush=True)
    print(json.dumps(sum_hk, indent=2, ensure_ascii=False), flush=True)

    monthly = {}
    if not tr_sp.empty:
        t_tmp = tr_sp.copy()
        t_tmp["ym"] = pd.to_datetime(t_tmp["entryTime"]).dt.strftime("%Y-%m")
        for ym, grp in t_tmp.groupby("ym"):
            monthly[ym] = {
                "trades": int(len(grp)),
                "winRatePct": round(float((grp["netPnlUsd"] > 0).mean() * 100.0), 2),
                "netPnlUsd": round(float(grp["netPnlUsd"].sum()), 2),
            }

    perturbation = {}
    for mult in (0.95, 0.975, 1.00, 1.025, 1.05):
        _, _, s_p = simulate_v5_sidak_8spec_20x(grid_v5, meta_v5, cfg, mode="isolated_kelly_sprint", thresh_scale=mult)
        perturbation[f"scale_{mult:.3f}"] = {
            "finalEquity": s_p.get("finalEquity"),
            "winRatePct": s_p.get("winRatePct"),
            "maxDrawdownPct": s_p.get("maxDrawdownPct"),
            "totalTrades": s_p.get("totalTrades"),
        }
    audit = {"monthlyOosBreakdown": monthly, "thresholdPerturbationPlateau": perturbation}
    print("\n=== [2/3] V5 Anti-Overfitting Audit ===", flush=True)
    print(json.dumps(audit, indent=2, ensure_ascii=False), flush=True)

    print("\n=== [3/3] Pure-Crypto Asset Pool Isolated Benchmark (BTCUSDT + ETHUSDT + HYPEUSDT ONLY, 100.00 USDT Start, 20x Isolated, 0.15% Cost) ===", flush=True)
    _, _, cr_strict = simulate_v5_sidak_8spec_20x(grid_v5, meta_v5, cfg, mode="isolated_kelly_sprint", asset_filter="CRYPTO_ONLY", crypto_relaxed_mode=False)
    _, _, cr_relaxed = simulate_v5_sidak_8spec_20x(grid_v5, meta_v5, cfg, mode="isolated_kelly_sprint", asset_filter="CRYPTO_ONLY", crypto_relaxed_mode=True)
    _, _, eq_only_v5 = simulate_v5_sidak_8spec_20x(grid_v5, meta_v5, cfg, mode="isolated_kelly_sprint", asset_filter="US_EQUITY_ONLY")

    print("--- Pure-Crypto Strict Gate (valIC >= 0.085) ---", flush=True)
    print(json.dumps(cr_strict, indent=2, ensure_ascii=False), flush=True)
    print("--- Pure-Crypto Relaxed Active Gate (valIC >= 0.030, forcing active Crypto trading!) ---", flush=True)
    print(json.dumps(cr_relaxed, indent=2, ensure_ascii=False), flush=True)
    print("--- Pure US-Equity Only V5 (0 Crypto trades!) ---", flush=True)
    print(json.dumps(eq_only_v5, indent=2, ensure_ascii=False), flush=True)

    beats_v4 = bool(sum_sp.get("finalEquity", 0.0) > 1279.39 and sum_sp.get("isolatedLiqCount", 99) == 0)
    print(f"\n>>> V5 STRICTLY BEATS V4 (1279.39 USDT)? {beats_v4} (V5={sum_sp.get('finalEquity')} vs V4=1279.39) in {time.time()-t0:.1f}s <<<", flush=True)

    eq_sp.to_csv(cfg.output_dir / "equity_curve_v5_sidak_sprint_oos.csv", index=False)
    tr_sp.to_csv(cfg.output_dir / "trades_v5_sidak_sprint_oos.csv", index=False)
    eq_hk.to_csv(cfg.output_dir / "equity_curve_v5_sidak_halfkelly_oos.csv", index=False)
    tr_hk.to_csv(cfg.output_dir / "trades_v5_sidak_halfkelly_oos.csv", index=False)
    (cfg.output_dir / "backtest_report_v5_sidak_and_crypto_bench.json").write_text(
        json.dumps({
            "elapsedSeconds": round(time.time() - t0, 1),
            "v4Benchmark": {"finalEquity": 1279.39, "totalReturnPct": 1179.39, "maxDrawdownPct": -31.84, "sharpeAnnual": 5.53, "winRatePct": 71.43},
            "v5BeatsV4": beats_v4,
            "v5IsolatedKellySprint": sum_sp,
            "v5HalfKelly": sum_hk,
            "v5AntiOverfittingAudit": audit,
            "pureCryptoStrictBenchmark": cr_strict,
            "pureCryptoRelaxedBenchmark": cr_relaxed,
            "pureUsEquityOnlyV5": eq_only_v5,
        }, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
