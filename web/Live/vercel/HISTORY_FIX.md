# Position history

The old collector detected disappearing in-memory snapshots, queried only five
minutes of fills, and deduplicated by a three-minute detection-time window. This
lost partial closes, duplicated records across serverless instances, and reported
snapshot times as execution times. The UI also rounded quantities >= 1 to integers.

`lib/position-history.js` rebuilds complete position cycles from paginated fills,
separates hedge sides, handles one-way reversals, and deduplicates by symbol/trade
ID. The endpoint discovers symbols through income history, current positions, and
previously observed symbols. It replaces the legacy list at read time; the old
Redis records remain available for rollback and symbol discovery.

Scope: latest 30 days, at most 200 completed cycles, cached for five minutes.
A Redis lock serializes backfills across instances. Income discovery is cached for ten minutes. Per-symbol results persist for a
day and rebuild when positions or the latest income timestamp change. A shared budget reserves at most
1200 request-weight units per minute for history; initial backfills can take several
minutes for accounts with many symbols. Cycles
already open at the beginning of this window are omitted because their full entry
history is unavailable. Net PnL includes USDT trading commissions and funding payments. Funding is
matched against all exposure intervals, including incomplete and still-open
positions. Funding that overlaps both hedge sides cannot be allocated by the
public income API, so net PnL is unknown rather than guessed. Non-USDT commissions cannot be converted reliably by this
endpoint, so net PnL is unknown in that case. Leverage and margin mode are not
reported by the public fills API, so closed records show the most recent values
snapshotted from live positions on each poll (Redis `posmeta:<slug>` hash,
keyed by symbol/side); ROI is derived from that snapshot leverage and net PnL.
Cycles closed before any snapshot existed still show these fields as unknown.

Validation: `npm test`, `node --check api/index.js`.
Tests use synthetic fills, not private account data from the screenshots.

Deployment root is `web2/vercel`. Existing Vercel environment variables are still
required. This project's `vercel.json` enables automatic Git deployments from the linked
GitHub repository; pushes to `main` deploy to production. After deployment, the history
endpoint rebuilds records on its first successful request; no Redis deletion is
required.

The UI floors displayed closed PnL to two decimals and preserves eight decimals
in the tooltip. Quantity formatting preserves up to eight decimal places.
