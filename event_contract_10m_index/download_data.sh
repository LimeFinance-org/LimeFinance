#!/usr/bin/env bash
# Download 1m klines from data.binance.vision (works where fapi.binance.com is geo-blocked).
# Usage: bash download_data.sh [LAST_MONTH=2026-10] [EXTRA_DAYS="2026-11-01 2026-11-02 ..."]
set -u
cd "$(dirname "$0")"; mkdir -p data/raw; cd data/raw
LAST=${1:-2026-10}; DAYS=${2:-}
for sym in BTCUSDT ETHUSDT; do
 for kind in indexPriceKlines klines premiumIndexKlines spot; do
  if [ $kind = spot ]; then B=https://data.binance.vision/data/spot; K=klines; else B=https://data.binance.vision/data/futures/um; K=$kind; fi
  mkdir -p $kind/$sym
  for y in 2023 2024 2025 2026 2027; do for m in 01 02 03 04 05 06 07 08 09 10 11 12; do
    ym=$y-$m; [[ "$ym" > "$LAST" ]] && continue
    f=$sym-1m-$ym.zip; [ -s $kind/$sym/$f ] && continue
    for i in 1 2 3 4; do curl -sS -f -m 180 -o $kind/$sym/$f $B/monthly/$K/$sym/1m/$f && break; sleep $((2**i)); done || echo "MISS $kind $f"
  done; done
  for d in $DAYS; do f=$sym-1m-$d.zip; curl -sS -f -m 60 --retry 3 -o $kind/$sym/$f $B/daily/$K/$sym/1m/$f || echo "MISS $kind $f"; done
 done
done
echo DONE
