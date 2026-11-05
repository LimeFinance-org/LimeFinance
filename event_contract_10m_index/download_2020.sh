#!/usr/bin/env bash
# 2020 history (final untouched holdout for V3) for the core 1m sources.
set -u
cd "$(dirname "$0")/data/raw"
B=https://data.binance.vision/data
get() { [ -s "$2" ] && return 0; for i in 1 2 3 4; do curl -sS -f -m 180 -o "$2" "$1" && return 0; sleep $((2**i)); done; echo "MISS $1"; }
for sym in BTCUSDT ETHUSDT; do
 for kind in indexPriceKlines klines premiumIndexKlines spot; do
  if [ $kind = spot ]; then U=$B/spot/monthly/klines; else U=$B/futures/um/monthly/$kind; fi
  for m in 01 02 03 04 05 06 07 08 09 10 11 12; do get $U/$sym/1m/$sym-1m-2020-$m.zip $kind/$sym/$sym-1m-2020-$m.zip; done
 done
done
echo DONE
