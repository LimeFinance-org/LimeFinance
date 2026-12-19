import json
import time
from typing import Dict, List, Tuple
import numpy as np
import pandas as pd

from lime_quant.backtester import summarize_performance
from lime_quant.backtester_5m import IsolatedPosition5m, _compute_best_3d_burst_pct
from lime_quant.config import QuantConfig
from lime_quant.labeling_5m import MAX_HOLD_BARS_5M
from run_pipeline_v2_4spec import build_v2_4specialist_grid
from run_pipeline_v5_regime_pyramid import _build_pretest_regime_weight_lookup, _lookup_regime_w


def build_v3_6specialist_grid(cfg: QuantConfig) -> Tuple[pd.DataFrame, dict]:
    """
    Incremental V3 Architecture (strictly extending V2's proven 4-specialist base, never discarding V2!):
      - Specialists A, B, C, D from V2 (24-sym Blue-Chip OI+Depth, 2Yr Teacher, 15m Macro Wave, Time-Decay 30-Sym)
      - Specialist E: 52-Ticker (45 Stocks + 7 Macro Indices: ^VIX, ^NDX, ^GSPC, SMH, IGV, IWM, ^TNX) 2-Yr Teacher
                      + Binance 1m Intra-5m Microstructure + Full 30-Symbol BookDepth + Live Funding Rate (Full History)
      - Specialist F: Exponential Recency-Weighted (tau=48d) 52-Ticker Macro + Binance 1m Micro + 30-Sym BookDepth
      - Live 1m Intra-5m Micro-Exhaustion (`m1_last1_ofi`, `m1_ofi_rev`) & Live Yahoo Hourly VIX Shock (`macro_vix_z18`)
    """
    g_v2, m_v2 = build_v2_4specialist_grid(cfg)
    cache_dir = cfg.data_dir / "pure_binance_v3"

    g_hyb = pd.read_parquet(cache_dir / "ensemble_scored_grid_v3_hybrid_super.parquet")
    m_hyb = json.loads((cache_dir / "ensemble_meta_logs_v3_hybrid_super.json").read_text(encoding="utf-8"))

    vix_cache = cache_dir / "sep26_macro_vix_slice.parquet"
    if vix_cache.exists():
        p_hyb = pd.read_parquet(vix_cache)
    else:
        sep26_ms = int(pd.Timestamp("2026-09-26", tz="UTC").timestamp() * 1000)
        p_hyb = pd.read_parquet(
            cache_dir / "labeled_panel_v3_hybrid_52yahoo_1m_depth30.parquet",
            columns=["open_time", "symbol", "macro_vix_z18", "macro_vix_r1_z"],
        )
        p_hyb = p_hyb[p_hyb["open_time"] >= sep26_ms]
        p_hyb.to_parquet(vix_cache, index=False)

    sub_ef = g_hyb[[
        "open_time", "symbol",
        "m1_last1_ofi", "m1_ofi_rev",
        "zb_l", "pb_l", "eb_l", "zb_s", "pb_s", "eb_s",
        "zd_l", "pd_l", "ed_l", "zd_s", "pd_s", "ed_s",
    ]].rename(columns={
        "zb_l": "ze_l", "pb_l": "pe_l", "eb_l": "ee_l",
        "zb_s": "ze_s", "pb_s": "pe_s", "eb_s": "ee_s",
        "zd_l": "zf_l", "pd_l": "pf_l", "ed_l": "ef_l",
        "zd_s": "zf_s", "pd_s": "pf_s", "ed_s": "ef_s",
    })

    grid = (
        g_v2.merge(sub_ef, on=["open_time", "symbol"], how="left")
        .merge(p_hyb, on=["open_time", "symbol"], how="left")
        .sort_values(["open_time", "symbol"])
        .reset_index(drop=True)
    )
    for col in ("m1_last1_ofi", "m1_ofi_rev", "macro_vix_z18", "macro_vix_r1_z"):
        grid[col] = grid[col].fillna(0.0).astype("float32")

    meta = dict(m_v2)
    meta["specialistE_52TickerMacro_1m_Depth30"] = m_hyb["specialistB_2YrExt_30Sym"]
    meta["specialistF_Decay_52TickerMacro_1m_Depth30"] = m_hyb["specialistD_PureBinance_Decay30Sym"]
    return grid, meta


def simulate_v3_super_20x(
    grid: pd.DataFrame,
    meta_logs: dict,
    cfg: QuantConfig,
    start_utc: str = "2026-10-01",
    mode: str = "isolated_kelly_sprint",
    use_m1_and_vix_boost: bool = True,
) -> Tuple[pd.DataFrame, pd.DataFrame, dict]:
    start_ms = int(pd.Timestamp(start_utc, tz="UTC").timestamp() * 1000)
    df = grid[grid["open_time"] >= start_ms].sort_values(["open_time", "symbol"]).reset_index(drop=True)

    day_ms = 86400 * 1000
    reg_lut = _build_pretest_regime_weight_lookup(meta_logs)

    # Strict pre-test regime gates (100% pre-test calibration metrics — zero test leakage!)
    reg_lut["D"] = []
    for row in meta_logs.get("specialistD_TimeDecay_30Sym", []):
        t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
        t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
        min_cr_ic = 0.085 if row["assetClass"] == "Crypto" else 0.038
        wl = float(np.clip(row.get("longValIC", 0.0) / 0.05, 0.75, 1.45)) if (row.get("longGate", 0) > 0.5 and row.get("longValIC", 0) >= min_cr_ic) else 0.0
        ws = float(np.clip(row.get("shortValIC", 0.0) / 0.045, 0.75, 1.45)) if (row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0) >= min_cr_ic) else 0.0
        reg_lut["D"].append((t0, t1, row["assetClass"], wl, ws))

    # For new 52-Ticker Macro + 1m Micro Specialists E & F: require strict pre-test LONG validation
    # (`longValIC >= 0.065` & `longValBps >= 35.0`) so noisy dip-buying never fires against structural retail-long crowding,
    # while letting verified high-IC SHORT & Crypto regimes (`shortValIC >= 0.050`, `shortValBps >= 25.0`) fire cleanly!
    for key_code, meta_key in [
        ("E", "specialistE_52TickerMacro_1m_Depth30"),
        ("F", "specialistF_Decay_52TickerMacro_1m_Depth30"),
    ]:
        reg_lut[key_code] = []
        for row in meta_logs.get(meta_key, []):
            t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
            t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
            if row["assetClass"] == "Crypto":
                wl = 1.15 if (row.get("longGate", 0) > 0.5 and row.get("longValIC", 0) >= 0.085 and row.get("longValBps", 0) >= 30.0) else 0.0
                ws = 1.15 if (row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0) >= 0.085 and row.get("shortValBps", 0) >= 30.0) else 0.0
            else:
                wl = float(np.clip(row.get("longValIC", 0.0) / 0.055, 0.75, 1.40)) if (
                    row.get("longGate", 0) > 0.5 and row.get("longValIC", 0.0) >= 0.065 and row.get("longValBps", 0.0) >= 35.0
                ) else 0.0
                ws = float(np.clip(row.get("shortValIC", 0.0) / 0.045, 0.80, 1.48)) if (
                    row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0.0) >= 0.050 and row.get("shortValBps", 0.0) >= 25.0
                ) else 0.0
            reg_lut[key_code].append((t0, t1, row["assetClass"], wl, ws))

    for k, log_key in [("A", "specialistA_5m_OI_Depth"), ("B", "specialistB_2YrExt_30Sym")]:
        filtered = []
        for row in meta_logs.get(log_key, []):
            t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
            t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
            if row["assetClass"] == "Crypto":
                wl = 1.15 if (row.get("longGate", 0) > 0.5 and row.get("longValIC", 0) >= 0.085 and row.get("longValBps", 0) >= 30.0) else 0.0
                ws = 1.15 if (row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0) >= 0.085 and row.get("shortValBps", 0) >= 30.0) else 0.0
            else:
                wl = float(np.clip(row.get("longValIC", 0.0) / 0.05, 0.70, 1.45)) if row.get("longGate", 0) > 0.5 else 0.0
                ws = float(np.clip(row.get("shortValIC", 0.0) / 0.045, 0.75, 1.45)) if row.get("shortGate", 0) > 0.5 else 0.0
            filtered.append((t0, t1, row["assetClass"], wl, ws))
        reg_lut[k] = filtered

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
    ]
    ot = df["open_time"].values
    bounds = np.flatnonzero(np.r_[True, ot[1:] != ot[:-1], True])
    uniq_ts = ot[bounds[:-1]]
    recs = list(zip(*(df[c].values for c in cols)))
    slices = [recs[bounds[i]:bounds[i + 1]] for i in range(len(uniq_ts))]

    max_slots = 5 if mode == "isolated_kelly_sprint" else 6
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
                    trail_base_pct=req["trail_pct"], trail_tight_pct=req["watr_eff"] * 0.44,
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

        wa_cr_l, wa_cr_s = _lookup_regime_w(reg_lut["A"], ts, "Crypto")
        wb_cr_l, wb_cr_s = _lookup_regime_w(reg_lut["B"], ts, "Crypto")
        wc_cr_l, wc_cr_s = _lookup_regime_w(reg_lut["C"], ts, "Crypto")
        wd_cr_l, wd_cr_s = _lookup_regime_w(reg_lut["D"], ts, "Crypto")
        we_cr_l, we_cr_s = _lookup_regime_w(reg_lut["E"], ts, "Crypto")
        wf_cr_l, wf_cr_s = _lookup_regime_w(reg_lut["F"], ts, "Crypto")

        candidates = []
        for r in snap:
            sym, ac = r[0], r[1]
            if not r[7] or sym in positions or (ts - last_exit_ts.get(sym, 0)) < cooldown_ms:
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
            else:
                wa_l, wa_s = wa_cr_l, wa_cr_s
                wb_l, wb_s = wb_cr_l, wb_cr_s
                wc_l, wc_s = wc_cr_l, wc_cr_s
                wd_l, wd_s = wd_cr_l, wd_cr_s
                we_l, we_s = we_cr_l, we_cr_s
                wf_l, wf_s = wf_cr_l, wf_cr_s

            za_l, pa_l, ea_l, za_s, pa_s, ea_s = float(r[16]), float(r[17]), float(r[18]), float(r[19]), float(r[20]), float(r[21])
            zb_l, pb_l, eb_l, zb_s, pb_s, eb_s = float(r[22]), float(r[23]), float(r[24]), float(r[25]), float(r[26]), float(r[27])
            zc_l, pc_l, ec_l, zc_s, pc_s, ec_s = float(r[28]), float(r[29]), float(r[30]), float(r[31]), float(r[32]), float(r[33])
            zd_l, pd_l, ed_l, zd_s, pd_s, ed_s = float(r[34]), float(r[35]), float(r[36]), float(r[37]), float(r[38]), float(r[39])
            ze_l, pe_l, ee_l, ze_s, pe_s, ee_s = float(r[40]), float(r[41]), float(r[42]), float(r[43]), float(r[44]), float(r[45])
            zf_l, pf_l, ef_l, zf_s, pf_s, ef_s = float(r[46]), float(r[47]), float(r[48]), float(r[49]), float(r[50]), float(r[51])

            min_ec_net = max(0.0007, 0.22 * watr_val)
            long_flow_ok = (ofi3 > -0.28) and ((not use_m1_and_vix_boost) or (m1_last > -0.60))
            short_flow_ok = (ofi3 < 0.22) and ((not use_m1_and_vix_boost) or (m1_last < 0.58))

            long_votes = []
            short_votes = []

            if long_flow_ok:
                if wa_l > 0 and (not np.isnan(za_l)) and (2.30 <= za_l <= 2.75) and (pa_l >= 0.50) and (ea_l >= 0.0004):
                    long_votes.append((za_l, pa_l, ea_l, wa_l))
                if wb_l > 0 and (not np.isnan(zb_l)) and (2.30 <= zb_l <= 2.78) and (pb_l >= 0.50) and (eb_l >= 0.0004):
                    long_votes.append((zb_l, pb_l, eb_l, wb_l))
                if wc_l > 0 and (not np.isnan(zc_l)) and (zc_l >= 2.75) and (pc_l >= 0.495) and (ec_l >= min_ec_net):
                    long_votes.append((zc_l, pc_l, ec_l, wc_l))
                if wd_l > 0 and (not np.isnan(zd_l)) and (2.30 <= zd_l <= 2.78) and (pd_l >= 0.50) and (ed_l >= 0.0004):
                    long_votes.append((zd_l, pd_l, ed_l, wd_l))
                if we_l > 0 and (not np.isnan(ze_l)) and (2.35 <= ze_l <= 2.78) and (pe_l >= 0.51) and (ee_l >= 0.0005):
                    long_votes.append((ze_l, pe_l, ee_l, we_l))
                if wf_l > 0 and (not np.isnan(zf_l)) and (2.35 <= zf_l <= 2.78) and (pf_l >= 0.51) and (ef_l >= 0.0005):
                    long_votes.append((zf_l, pf_l, ef_l, wf_l))

            if short_flow_ok:
                if wa_s > 0 and (not np.isnan(za_s)) and (2.60 <= za_s <= 3.85) and (pa_s >= 0.50) and (ea_s >= 0.0004):
                    short_votes.append((za_s, pa_s, ea_s, wa_s))
                if wb_s > 0 and (not np.isnan(zb_s)) and (2.55 <= zb_s <= 3.85) and (pb_s >= 0.50) and (eb_s >= 0.0004):
                    short_votes.append((zb_s, pb_s, eb_s, wb_s))
                if wc_s > 0 and (not np.isnan(zc_s)) and (zc_s >= 2.70) and (pc_s >= 0.495) and (ec_s >= min_ec_net):
                    short_votes.append((zc_s, pc_s, ec_s, wc_s))
                if wd_s > 0 and (not np.isnan(zd_s)) and (2.60 <= zd_s <= 3.85) and (pd_s >= 0.50) and (ed_s >= 0.0004):
                    short_votes.append((zd_s, pd_s, ed_s, wd_s))
                if we_s > 0 and (not np.isnan(ze_s)) and (2.62 <= ze_s <= 3.85) and (pe_s >= 0.51) and (ee_s >= 0.0005):
                    short_votes.append((ze_s, pe_s, ee_s, we_s))
                if wf_s > 0 and (not np.isnan(zf_s)) and (2.62 <= zf_s <= 3.85) and (pf_s >= 0.51) and (ef_s >= 0.0005):
                    short_votes.append((zf_s, pf_s, ef_s, wf_s))

            if long_votes and short_votes:
                continue
            elif long_votes:
                side = 1
                best_v = max(long_votes, key=lambda v: v[0] * v[1] * v[3])
                c_boost = 1.24 if len(long_votes) >= 2 else 1.00
                micro_macro_mult = 1.04 if (use_m1_and_vix_boost and m1_rev > 0.12) else 1.00
            elif short_votes:
                side = -1
                best_v = max(short_votes, key=lambda v: v[0] * v[1] * v[3])
                c_boost = 1.26 if len(short_votes) >= 3 else (1.22 if len(short_votes) >= 2 else 1.00)
                # When Binance 1m order flow turns negative (`m1_rev < -0.10`) OR live Yahoo VIX hourly regime is elevated (`vix_z18 > 0.8`), boost overextended short conviction!
                micro_macro_mult = 1.00
                if use_m1_and_vix_boost:
                    if m1_rev < -0.10:
                        micro_macro_mult *= 1.03
                    if vix_z18 > 0.80:
                        micro_macro_mult *= 1.03
            else:
                continue

            dir_z, prob, exp_net, reg_w = best_v
            reg_scale = float(np.clip(reg_w, 0.85, 1.35))
            prob_eff = min(0.91, prob * (1.03 if c_boost > 1.0 else 1.00))
            sl_d = float(np.clip(max(float(r[9]), 0.0085), 0.0085, 0.0250))

            candidates.append({
                "symbol": sym, "asset_class": ac, "sector": r[2], "side": side,
                "prob": prob_eff, "dir_z": dir_z * c_boost * micro_macro_mult * (0.85 + 0.15 * reg_scale),
                "exp_net": exp_net * c_boost, "reg_scale": reg_scale,
                "watr_eff": watr_val, "sl_pct": sl_d,
                "act_pct": max(float(r[10]), sl_d * 1.06), "trail_pct": float(r[11]),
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
    if not tr_df.empty:
        summary["longTrades"] = int((tr_df["side"] == "LONG").sum())
        summary["shortTrades"] = int((tr_df["side"] == "SHORT").sum())
        summary["meanHoldMins"] = round(float(tr_df["holdMins"].mean()), 1)
    return eq_df, tr_df, summary


def main():
    t0 = time.time()
    cfg = QuantConfig()
    grid, meta = build_v3_6specialist_grid(cfg)

    eq_hk, tr_hk, sum_hk = simulate_v3_super_20x(grid, meta, cfg, mode="half_kelly", use_m1_and_vix_boost=True)
    eq_sp, tr_sp, sum_sp = simulate_v3_super_20x(grid, meta, cfg, mode="isolated_kelly_sprint", use_m1_and_vix_boost=True)

    print("=== V3 6-Specialist (V2 Base + 52-Ticker Yahoo Macro/Sector + Binance 1m Micro + 30-Sym Depth) Half-Kelly ===", flush=True)
    print(json.dumps(sum_hk, indent=2, ensure_ascii=False), flush=True)

    print("\n=== V3 6-Specialist Isolated Kelly Sprint (vs V2 = 469.83 USDT / +369.83%) ===", flush=True)
    print(json.dumps(sum_sp, indent=2, ensure_ascii=False), flush=True)

    beats_v2 = (
        sum_sp.get("finalEquity", 0.0) > 469.83
        and sum_sp.get("isolatedLiqCount", 99) == 0
    )
    print(
        f"\n>>> V3 STRICTLY BEATS V2 (469.83 USDT)? {beats_v2} "
        f"(V3={sum_sp.get('finalEquity')} vs V2=469.83, MaxDD={sum_sp.get('maxDrawdownPct')}% vs V2=-31.09%, Sharpe={sum_sp.get('sharpeAnnual')} vs V2=5.02) in {time.time()-t0:.2f}s <<<",
        flush=True,
    )

    if beats_v2:
        eq_sp.to_csv(cfg.output_dir / "equity_curve_v3_6spec_sprint_oos.csv", index=False)
        tr_sp.to_csv(cfg.output_dir / "trades_v3_6spec_sprint_oos.csv", index=False)
        eq_hk.to_csv(cfg.output_dir / "equity_curve_v3_6spec_halfkelly_oos.csv", index=False)
        tr_hk.to_csv(cfg.output_dir / "trades_v3_6spec_halfkelly_oos.csv", index=False)
        (cfg.output_dir / "backtest_report_v3_6spec.json").write_text(
            json.dumps({
                "elapsedSeconds": round(time.time() - t0, 2),
                "v1Benchmark": {"finalEquity": 431.78, "totalReturnPct": 331.78, "maxDrawdownPct": -31.09, "sharpeAnnual": 4.91},
                "v2Benchmark": {"finalEquity": 469.83, "totalReturnPct": 369.83, "maxDrawdownPct": -31.09, "sharpeAnnual": 5.02},
                "v3BeatsV2": True,
                "v3HalfKelly": sum_hk,
                "v3IsolatedKellySprint": sum_sp,
            }, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )


if __name__ == "__main__":
    main()
