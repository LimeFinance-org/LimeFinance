# EMA/MTF strict research protocol

This experiment tests the EMA34/EMA60/EMA80/EMA200 close-based architectures requested by the user.

## Data and split

- Data root: `kline_rolling_round5_day1`, with 1m, 3m, 5m, and 15m files.
- The complete study interval is detected from the 15m files.
- The chronological first half is development data. The remaining half is frozen OOS.
- The OOS candidate file is created from `metrics_dev.csv` only. OOS metrics are not read during selection.
- The universe is quality-gated on development-window coverage, then ranked by 15m quote volume from the development half only. It contains exactly 100 symbols; OOS rows are not used for membership or ranking.

## Causality and fills

- Indicators use only completed bars through the signal bar close.
- A signal on entry timeframe bar `i` is filled at bar `i+1` open.
- A larger-timeframe state is aligned only after the larger bar close is known; no partial higher-timeframe bar is used.
- One net position is allowed per symbol/configuration. A same-bar exit cannot re-enter.
- Stop has precedence over target when both are inside one bar because OHLC data cannot identify the intrabar order.
- A stop/target gap is filled at the worse bar open.
- Long and short returns use the same linear execution formula.
- Each side charges 5 bp fee and 1 bp slippage. Stop and target are exactly 1:1 at 1%, 3%, 5%, 10%, or 15%.
- Positions are closed at phase end; gaps are closed at the last available close.

## Strategy matrix

- Architectures: 1m->1m, 3m->3m, 5m->5m, 15m->15m, 15m->1m, 15m->3m, 5m->1m, and 5m->3m.
- Trend state: full EMA stack, persistent full stack, and ADX/slope-gated EMA stack variants.
- Entry families: EMA34/EMA60/EMA80/EMA200 cross, long EMA cross, persistent cross, price reclaim/touch of EMA34 or EMA60, EMA pullback confirmation, slope reclaim, and RSI trend pullback.
- Hold limits: 60, 180, and 720 minutes.

## Acceptance

The OOS report separately checks mean signals/day >= 50, win rate >= 70%, net sum >= 100 percentage points, and the intersection of all three. No result is approved for live orders by this experiment.
