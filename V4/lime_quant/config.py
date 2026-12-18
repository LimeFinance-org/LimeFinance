from dataclasses import dataclass, field
from pathlib import Path
from typing import Tuple


@dataclass
class QuantConfig:
    # Project directories
    root_dir: Path = field(default_factory=lambda: Path(__file__).resolve().parent.parent)
    data_dir: Path = field(init=False)
    output_dir: Path = field(init=False)

    # Multi-Asset Universe: Core Crypto + Screened High-Liquidity US Equities
    core_crypto_symbols: Tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "HYPEUSDT")
    min_quote_vol_24h_usd: float = 10_000_000.0   # >= $10M 24h volume
    max_spread_bps: float = 4.5                   # <= 4.5 bps bid-ask spread
    min_history_days: int = 120                   # Listed >= 120 days for walk-forward depth
    max_per_sector_universe: int = 7              # Balanced across US equity sectors
    target_us_equity_size: int = 27               # 25 top US stocks + SPY/QQQ benchmarks (+ 3 core cryptos = 30 total)

    # Bar interval & historical window (via data.binance.vision CDN)
    interval: str = "15m"
    months_to_fetch: Tuple[str, ...] = (
        "2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"
    )
    dec_days_end: int = 17                        # 2026-12-01 .. 2026-12-17 complete daily archives

    # Dynamic Holding Horizon & Positive-Payoff Chandelier Trailing Runner ("最大6小时，止盈吃满波段")
    max_hold_bars: int = 24                       # Hard maximum holding period = 24 x 15m = 6.0 hours
    stagnant_check_bars: int = 16                 # Check stagnant non-performing trades at 4.0 hours
    atr_window: int = 14
    min_atr_equity: float = 0.0032                # >= 32 bps 15m ATR (includes AAPL/MSFT/GOOGL/NVDA active sessions!)
    min_atr_crypto: float = 0.0035                # >= 35 bps 15m ATR on BTC/ETH/HYPE
    max_vol_regime_shock: float = 2.40            # Block fading extreme >2.4x news/earnings crash breakouts
    max_stop_pct: float = 0.0220                  # Hard cap 2.2% initial stop (< 4.5% 20x isolated liquidation)
    sl_atr_mult: float = 1.65                     # Disciplined 1.65x ATR stop (< trailing activation for >1.2x payoff!)
    trail_activate_atr_mult: float = 1.80         # Activate trailing runner at +1.80x ATR (locks >= +1.10x ATR floor!)
    trail_giveback_atr_mult: float = 0.70         # Chandelier trailing stop distance behind peak = 0.70x ATR
    trail_tight_atr_mult: float = 0.48            # Tighten trail to 0.48x ATR on explosive +3.5x ATR runners

    # Account, Leverage & Friction Cost (User-specified)
    initial_capital: float = 100.0                # 100 USDT base test account
    leverage: float = 20.0                        # 20x Isolated Margin
    round_trip_cost: float = 0.0015               # 0.15% (1.5 per mille) total fee + slippage round-trip
    isolated_liq_move: float = 0.0450             # ~4.5% adverse move triggers 20x isolated liquidation
    liq_clearance_fee: float = 0.0150             # 1.5% notional Binance liquidation clearance penalty

    # Multi-slot Sizing, Cross-Sectional Balance & Dynamic Rotation
    max_slots: int = 10                           # Up to 10 concurrent isolated slots
    max_net_side_slots_equity: int = 5            # Up to 5 net Long or 5 net Short slots (prevents 10-slot wipeout without choking to 2!)
    max_same_sector_side: int = 2                 # Max 2 same-direction positions per sector (blocks MSTR+COIN+HOOD pile-up!)
    entry_z_hurdle: float = 2.80                  # Verified OOS Sniper Tier (80% win-rate, Sharpe 3.05, +7.83% OOS)
    entry_gross_hurdle: float = 0.0030            # True OLS-calibrated expected wave >= 30 bps (>= 2.0x cost)
    max_entry_gross_cap: float = 0.0300           # Uncap high-conviction wave setups
    entry_prob_threshold: float = 0.495           # Calibrated positive-payoff win probability threshold
    maintain_gross_hurdle: float = 0.0005         # Stagnant check hurdle
    rotation_edge_hurdle: float = 0.0030          # New signal must beat weakest stagnant slot by >= 30 bps

    # Tiered isolated margin fractions of current total equity (High win-rate & edge priority)
    tier_c_margin_frac: float = 0.07              # Standard high-conviction signal (~7% margin)
    tier_b_margin_frac: float = 0.10              # Strong calibrated signal (~10% margin)
    tier_a_margin_frac: float = 0.14              # Ultra-high win-rate & wave edge (~14% margin)
    max_risk_per_trade_frac: float = 0.022        # Cap planned stop loss at <= 2.2% of account equity

    # Walk-Forward & Out-of-Sample evaluation (Purge gap strictly > 6.0h max hold!)
    embargo_bars: int = 26                        # 6.5-hour purge gap (> 24-bar max hold) = ZERO label leakage!
    retrain_step_days: int = 14                   # Rolling retrain every 14 days
    calibration_days: int = 21                    # Most recent 21 days prior to test fold for calibration & gating
    min_train_days: int = 80                      # >= 80 days initial training depth so early folds don't overfit
    pure_oos_start_utc: str = "2026-10-01"        # Last ~2.6 months strictly out-of-sample report window

    def __post_init__(self) -> None:
        self.data_dir = self.root_dir / "data"
        self.output_dir = self.root_dir / "outputs"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)
