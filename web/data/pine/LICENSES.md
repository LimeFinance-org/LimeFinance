# Pine integration: licenses and source

Copyright (c) 2026 LimeFinance contributors.

With the project owner's authorization, the TradingData software subsystem is
licensed under GNU Affero General Public License version 3 only (AGPL-3.0-only):
`data/` application source (excluding separately licensed vendor files and images),
`server/`, `_worker.js`, `_routes.json`, `migrations/`, and `wrangler.jsonc`.
No warranty is provided, including fitness for trading or numerical equivalence
with TradingView. The homepage/brand assets are not relicensed by this notice.
Private user indicator scripts and database contents are user data, not published
as part of this distribution.

Full license: [AGPL-3.0](vendor/PineTS-LICENSE.txt).
Corresponding source, tests and deployment instructions:
https://github.com/LimeFinance-org/LimeSite

## Pinned dependencies (unmodified distributions)

- PineTS 0.9.33, LuxAlgo: AGPL-3.0-only.
  Source: https://github.com/LuxAlgo/PineTS/tree/64d57239dd8de0886e107b41f127b702e67fc1fb
  Reproduce: `npm pack pinets@0.9.33`; use `dist/pinets.min.browser.js`.
  https://github.com/LuxAlgo/PineTS (build scripts and full upstream source).
- Lightweight Charts 5.2.1, TradingView, Inc.: Apache-2.0.
  License and NOTICE are included alongside the vendored build.
  Source: https://github.com/tradingview/lightweight-charts/tree/v5.2.1
  Reproduce: `npm pack lightweight-charts@5.2.1`; use
  `dist/lightweight-charts.standalone.production.mjs`.

PineTS is an independent implementation, not TradingView's official Pine runtime.
Pine Script and TradingView are trademarks of TradingView, Inc.
