#!/usr/bin/env bash
# V2 extra data: 2021-2022 history for the core sources, other perps (breadth), daily futures metrics (OI / long-short).
set -u
cd "$(dirname "$0")/data/raw"
B=https://data.binance.vision/data
get() { [ -s "$2" ] && return 0; for i in 1 2 3 4; do curl -sS -f -m 180 -o "$2" "$1" && return 0; sleep $((2**i)); done; echo "MISS $1"; }
for sym in BTCUSDT ETHUSDT; do
 for kind in indexPriceKlines klines premiumIndexKlines spot; do
  if [ $kind = spot ]; then U=$B/spot/monthly/klines; else U=$B/futures/um/monthly/$kind; fi
  mkdir -p $kind/$sym
  for y in 2021 2022; do for m in 01 02 03 04 05 06 07 08 09 10 11 12; do get $U/$sym/1m/$sym-1m-$y-$m.zip $kind/$sym/$sym-1m-$y-$m.zip; done; done
 done
done
for sym in SOLUSDT BNBUSDT XRPUSDT DOGEUSDT; do
  mkdir -p klines/$sym
  for y in 2021 2022 2023 2024 2025 2026; do for m in 01 02 03 04 05 06 07 08 09 10 11 12; do
    [[ "$y-$m" > "2026-10" ]] && continue
    get $B/futures/um/monthly/klines/$sym/1m/$sym-1m-$y-$m.zip klines/$sym/$sym-1m-$y-$m.zip; done; done
  for d in 01 02 03 04; do get $B/futures/um/daily/klines/$sym/1m/$sym-1m-2026-11-$d.zip klines/$sym/$sym-1m-2026-11-$d.zip; done
done
for sym in BTCUSDT ETHUSDT; do
  mkdir -p metrics/$sym
  d=2021-12-01
  while [[ "$d" < "2026-11-05" ]]; do get $B/futures/um/daily/metrics/$sym/$sym-metrics-$d.zip metrics/$sym/$sym-metrics-$d.zip; d=$(date -u -d "$d + 1 day" +%F); done
done
echo DONE
