# Ranked signal research protocol

This is a separate research experiment, not a live-order implementation.

- Candidate signals are generated from completed 3m bars and a completed 15m EMA34/60/80/200 trend state.
- The candidate rule union, feature list, risk grid, hold grid, model class, and top-50-per-day policy are fixed in source before OOS evaluation.
- A signal is scored only from information available at its completed 3m close. It is filled on the next 3m open.
- The model is fit on earlier development events only. Three expanding development folds are used to choose one frozen risk/hold configuration. The final model is fit on all development events and then used once on OOS.
- OOS selection is cross-sectional by predicted score, capped at 50 accepted signals per day, with one non-overlapping net position per symbol.
- Stop/target are exactly 1:1 at 1%, 3%, 5%, 10%, or 15%; cost is 5 bp fee plus 1 bp slippage per side.
- Stop takes precedence when both stop and target appear in one OHLC bar; gaps are filled at the worse open; positions never re-enter on the same bar.
- OOS data is not used for model fitting, parameter selection, threshold selection, or symbol ranking.
