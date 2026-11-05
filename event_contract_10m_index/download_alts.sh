#!/usr/bin/env bash
# V4 fresh test assets: alt-coin index / premium / spot 1m (perp klines already downloaded by download_extra.sh), 2023-01..2026-11-04.
set -u
cd "$(dirname "$0")/data/raw"
B=https://data.binance.vision/data
get() { [ -s "$2" ] && return 0; for i in 1 2 3 4; do curl -sS -f -m 180 -o "$2" "$1" && return 0; sleep $((2**i)); done; echo "MISS $1"; }
for sym in SOLUSDT BNBUSDT XRPUSDT DOGEUSDT; do
 for kind in indexPriceKlines premiumIndexKlines spot klines; do
  if [ $kind = spot ]; then U=$B/spot; K=klines; else U=$B/futures/um; K=$kind; fi
  mkdir -p $kind/$sym
  for y in 2022 2023 2024 2025 2026; do for m in 01 02 03 04 05 06 07 08 09 10 11 12; do
    [[ "$y-$m" > "2026-10" ]] && continue; [[ "$y-$m" < "2022-12" ]] && continue
    get $U/monthly/$K/$sym/1m/$sym-1m-$y-$m.zip $kind/$sym/$sym-1m-$y-$m.zip; done; done
  for d in 01 02 03 04; do get $U/daily/$K/$sym/1m/$sym-1m-2026-11-$d.zip $kind/$sym/$sym-1m-2026-11-$d.zip; done
 done
done
echo DONE
