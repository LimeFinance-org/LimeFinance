import json
from pathlib import Path
import pandas as pd

from lime_quant.config import QuantConfig
from verify_universal_216_pit_rule import load_true_60sym_grid_with_real_bookdepth, run_universal_pit_config

SCRATCH = Path(r"C:\Users\baby\.gemini\antigravity\brain\15a4c872-8d95-4a08-9637-c88fafc43d25\scratch")
PIT_DIR = Path(r"c:\Users\baby\Desktop\LimeFinance\data\pit_market_v6")

cfg = QuantConfig()
pit_1d = pd.read_parquet(SCRATCH / "all_216_equities_1d_pit.parquet")
grid_all, grid_v5_core, meta_v5, core_eq_syms = load_true_60sym_grid_with_real_bookdepth(cfg)

print("=== [1] PIT Daily Volume Threshold Plateau Check (No hardcoded list, NYSE/NASDAQ spot anchored, 100.00 U start) ===", flush=True)
vol_plateau = {}
for v_m in [10.0, 12.5, 15.0, 17.5, 20.0]:
    eq_df, t_df, rep = run_universal_pit_config(grid_all, pit_1d, meta_v5, cfg, v_m * 1e6, 7, 0.0, True, mode="isolated_kelly_sprint", thresh_scale=1.00)
    vol_plateau[f"pit_{v_m:.1f}M"] = {
        "finalEquity": rep["finalEquity"],
        "winRatePct": rep["winRatePct"],
        "profitFactor": rep["profitFactor"],
        "maxDrawdownPct": rep["maxDrawdownPct"],
        "sharpeAnnual": rep["sharpeAnnual"],
        "totalTrades": rep["totalTrades"],
        "isolatedLiqCount": rep["isolatedLiqCount"],
        "minFreeCashUsd": rep["minFreeCashUsd"],
    }
    print(f"  PIT >= ${v_m:4.1f}M/day | Eq=${rep['finalEquity']:8.2f} | WR={rep['winRatePct']:5.2f}% ({rep['totalTrades']}tr) | PF={rep['profitFactor']:4.2f} | DD={rep['maxDrawdownPct']:6.2f}% | Sharpe={rep['sharpeAnnual']:4.2f} | Liq={rep['isolatedLiqCount']}", flush=True)

print("\n=== [2] +-5% Simultaneous Signal-Threshold Perturbation Plateau on PIT $15M ===", flush=True)
sig_plateau = {}
for sc in [0.950, 0.975, 1.000, 1.025, 1.050]:
    eq_df, t_df, rep = run_universal_pit_config(grid_all, pit_1d, meta_v5, cfg, 15e6, 7, 0.0, True, mode="isolated_kelly_sprint", thresh_scale=sc)
    sig_plateau[f"scale_{sc:.3f}"] = {
        "finalEquity": rep["finalEquity"],
        "winRatePct": rep["winRatePct"],
        "maxDrawdownPct": rep["maxDrawdownPct"],
        "totalTrades": rep["totalTrades"],
    }
    print(f"  thresh_scale={sc:.3f} | Eq=${rep['finalEquity']:8.2f} | WR={rep['winRatePct']:5.2f}% ({rep['totalTrades']}tr) | DD={rep['maxDrawdownPct']:6.2f}%", flush=True)

print("\n=== [3] Half-Kelly Conservative Tier on PIT $15M ===", flush=True)
eq_hk, t_hk, rep_hk = run_universal_pit_config(grid_all, pit_1d, meta_v5, cfg, 15e6, 7, 0.0, True, mode="half_kelly", thresh_scale=1.00)
print(f"  Half-Kelly PIT $15M | Eq=${rep_hk['finalEquity']:8.2f} | WR={rep_hk['winRatePct']:5.2f}% ({rep_hk['totalTrades']}tr) | PF={rep_hk['profitFactor']:4.2f} | DD={rep_hk['maxDrawdownPct']:6.2f}% | Sharpe={rep_hk['sharpeAnnual']:4.2f} | Liq={rep_hk['isolatedLiqCount']}", flush=True)

(PIT_DIR / "v6_pit15m_antifit_audit.json").write_text(
    json.dumps({"volThresholdPlateau": vol_plateau, "signalThresholdPlateau": sig_plateau, "halfKelly": rep_hk}, indent=2, ensure_ascii=False),
    encoding="utf-8",
)
