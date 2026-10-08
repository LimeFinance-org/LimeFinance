# fomo.family 用户「持仓列表 + 最近交易列表」接口规范

> 目标：给定一个用户主页链接（例如 `https://fomo.family/profile/unipcs`），
> 查询该用户的 **持仓列表（Holdings）** 与 **最近交易列表（Recent Transactions / Swaps）**。
> 本文档为自包含的接口规范，可直接交给任意具备 HTTP 能力的 AI / 程序实现。
> 所有字段、示例均来自对生产环境的真实抓包与实测（2026-09-04）。

---

## 0. 快速上手（TL;DR）

```
BASE = https://prod-api.fomo.family
所有请求：GET，必须带请求头  authorization: Bearer <PRIVY_TOKEN>

步骤：
1) 从 URL 取出 handle：      https://fomo.family/profile/{handle}   →  handle = "unipcs"
2) handle → userId：         GET /v2/users/userHandle/{handle}      →  responseObject.id
3) userId → 持仓列表：        GET /v2/users/{userId}/balances        →  responseObject.balances[]
   userId → 持仓/平仓头寸：    GET /trades?userId={userId}&orderBy=closedAt&tradeType=both
4) userId → 最近交易列表：     GET /v2/users/{userId}/swaps?limit=100 →  responseObject.swaps[]
```

---

## 1. 认证（Authentication）

### 1.1 唯一必需的认证头

| 请求头 | 是否必需 | 说明 |
|--------|---------|------|
| `authorization` | **必需** | 值形如 `Bearer <JWT>`。这是**唯一**影响鉴权的头。 |
| `x-supported-chains` | 强烈建议 | 不影响鉴权，但决定返回哪些链的数据（见 §6）。实测值：`1,56,143,4663,8453,1399811149` |
| `origin` / `referer` | 可选 | 建议带 `https://fomo.family` / `https://fomo.family/`，更贴近浏览器。 |
| `user-agent` | 可选 | 建议带浏览器 UA。 |
| `content-type` | 可选 | GET 无 body，可带 `application/json`。 |
| `cookie` | **不需要** | 站点 Cookie（`_ga`/`__cf_bm` 等）与鉴权无关。 |

> 实测结论：**只带 `authorization` 一个头即可返回 200**。其余头对鉴权非必需。

### 1.2 Token 是什么 / 怎么拿

- Token 是 **Privy** 签发的 JWT（`iss=privy.io`，`alg=ES256`），即"customer access token"。
- **有效期约 60 分钟**（`iat` → `exp` 相差 3600 秒）。过期后需重新获取。
- 获取方式（任选其一）：
  1. **浏览器 DevTools**：登录 `https://fomo.family` → 打开目标主页 → F12 → Network → 过滤 `prod-api.fomo.family` → 点任意请求 → Request Headers → 复制 `authorization` 的完整值。
  2. **导出 HAR**：在 DevTools Network 面板右键 → "Save all as HAR with content"，从 HAR 里解析出 `authorization` 头（本文档附带脚本即此方式）。

### 1.3 状态码约定（实测）

| HTTP | 含义 | 响应体样例 |
|------|------|-----------|
| `200` | 成功 | `{"success":true,...}` |
| `304` | 未变更（带缓存头时） | 空 body，复用上次结果 |
| `400` | 参数校验失败 | `{"errorCode":"ERR_VALIDATION_FAILED",...}`（如 `limit>100`、非法 `orderBy`） |
| `401` | 带了 token 但 JWT 无效/签名错/过期 | `{"success":false,"message":"Unexpected error in JWT authentication middleware"}` |
| `431` | **完全没带** `authorization` 头 | `{"error":"unauthorized"}` |

> ⚠️ 客户端实现注意：用 **curl 或标准 HTTP 库并显式设置请求头** 最稳妥。实测 Node 的 `undici`（内置 `fetch`）即使带正确 token 也可能被服务端判为 `430`；改用 `curl.exe`（或 Node `child_process` 调 curl）即正常 200。

---

## 2. 通用请求规范

- **Base URL**：`https://prod-api.fomo.family`
- **方法**：全部为 `GET`
- **路径参数**需 URL 编码（handle / userId）。
- **统一响应外层**：
  ```json
  { "success": true, "message": "...", "responseObject": { }, "statusCode": 200 }
  ```
  真正的数据在 **`responseObject`** 里。

### 最小可用 curl 模板

```bash
curl -sS --compressed "https://prod-api.fomo.family/<PATH>" \
  -H "authorization: Bearer <PRIVY_TOKEN>" \
  -H "x-supported-chains: 1,56,143,4663,8453,1399811149" \
  -H "origin: https://fomo.family" \
  -H "referer: https://fomo.family/" \
  -A "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
```

---

## 3. 步骤一：handle → userId

**接口**：`GET /v2/users/userHandle/{handle}`

- 路径参数 `handle`：主页 URL `https://fomo.family/profile/{handle}` 里的最后一段（如 `unipcs`）。

### 响应字段（`responseObject`）

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | string(UUID) | **userId**，后续所有接口都用它 |
| `userHandle` | string | 用户名（handle） |
| `displayName` | string | 显示名（如 `Unipcs`） |
| `address` | string | Solana 钱包地址 |
| `evmAddress` | string | EVM 钱包地址 |
| `profilePictureLink` | string\|null | 头像 URL |
| `description` | string\|null | 个人简介 |
| `following` / `followers` | number | 关注数 / 粉丝数 |
| `swapCount` | number | 逐笔交换总次数 |
| `numTrades` | number | 交易（头寸）总数 |
| `totalVolume` | number | 总交易量（USD） |
| `averageHoldTimeSeconds` | number | 平均持仓时长（秒） |
| `verified` / `private` / `isRestricted` | bool | 认证 / 私密 / 受限标记 |
| `clan` | object\|null | 所属公会 `{id,name,iconLink,role}` |
| `createdAt` | string(ISO8601) | 注册时间 |

### 实测样例（unipcs）

```bash
curl -sS --compressed "https://prod-api.fomo.family/v2/users/userHandle/unipcs" \
  -H "authorization: Bearer <PRIVY_TOKEN>"
```
```json
{
  "success": true,
  "message": "User found",
  "responseObject": {
    "id": "36adb85a-c0fd-5fa8-916d-8fdc32fe4237",
    "address": "FJDy9FDRy6bwGEUKuAC98bUtN8MkpE2pT7Dj7HE3Z7Q1",
    "evmAddress": "0x2ac082e252143c89c6e3bcb972e49855f9f6711c",
    "displayName": "Unipcs",
    "userHandle": "unipcs",
    "followers": 478996,
    "swapCount": 392,
    "numTrades": 2608,
    "totalVolume": 2373150.103118,
    "private": false
  },
  "statusCode": 200
}
```

---

## 4. 步骤二：持仓列表（Holdings）

持仓有**两个互补接口**，按需选用：

- **§4.1 `/balances`** —— UI"持仓"面板的权威来源：当前每个币的持有量、现价、市值、成本、收益率。
- **§4.2 `/trades`** —— 头寸（开仓/平仓）视角：入场价、已/未实现盈亏、开平仓时间。

### 4.1 余额/持仓 —— `GET /v2/users/{userId}/balances`

**响应 `responseObject`：**

| 字段 | 类型 | 说明 |
|------|------|------|
| `balances` | array | **持仓主列表**（每项一个代币持仓），见下 |
| `nativeEvmBalances` | array | 各 EVM 链原生币余额（可能为空） |
| `hyperliquidPerps` | object | Hyperliquid 永续合约仓位（有才出现） |
| `otherPnl` / `otherPnlV2` | number | 其它盈亏（USD） |
| `livePerpPnl` | number | 永续实时盈亏（USD） |

**`balances[]` 每项结构（5 个子对象）：**

```
balances[i]
├── balance            // 数量
│   ├── balance            string  原始整数余额（未除精度）
│   ├── shiftedBalance     number  人类可读数量（= 持有量）★
│   ├── tokenAddress       string  代币合约地址
│   └── tokenId            string  "{tokenAddress}:{networkId}"
├── tokenFilterResult  // 行情
│   ├── priceUSD           string  当前单价(USD) ★
│   ├── change24           string  24h 价格变化比例（0.317 = +31.7%）
│   ├── marketCap          string  市值
│   ├── volume1 / volume24 string  1h / 24h 成交量
│   └── token              object  { address, decimals, networkId, name★, symbol★, info{ imageSmallUrl, imageLargeUrl, ... }, launchpad }
├── userToken          // 用户该币的成本/盈亏
│   ├── humanAmountRemaining   number  剩余持有量（通常 = shiftedBalance）★
│   ├── averageEntryPriceUsd   number  平均入场价(USD)
│   ├── currentCostBasisUsd    number  当前成本基础(USD) ★（算收益率用）
│   ├── totalCostBasisUsd      number  累计成本(USD)
│   ├── currentRealizedPnlUsd  number  当前已实现盈亏
│   ├── totalRealizedPnlUsd    number  累计已实现盈亏
│   ├── holdingSince           string  开始持有时间(ISO8601)
│   ├── updatedAt              string  更新时间
│   └── wasSwapped             bool    是否发生过卖出/换仓
├── activeTrade        // 关联的活跃头寸（可能为 null）
│   └── { id, humanTokenAmount, avgEntryPrice, sumSwapOpen, realizedPnlUsd, closedAt(null=未平), createdAt, updatedAt, networkId, ... }
└── valuation          // 是否计入净值
    └── { useLivePrice, includeInEquity★, includeUnrealizedPnl, includeRealizedPnl }
```

**构造一行"持仓"的字段映射与公式：**

| UI 列 / 目标字段 | 取值来源 | 公式/说明 |
|------------------|----------|-----------|
| 代币符号 symbol | `tokenFilterResult.token.symbol` | 如 `PONS` |
| 代币名称 name | `tokenFilterResult.token.name` | 如 `Pons` |
| 图标 icon | `tokenFilterResult.token.info.imageSmallUrl` | |
| 持有量 quantity | `balance.shiftedBalance`（或 `userToken.humanAmountRemaining`） | |
| 现价 priceUsd | `Number(tokenFilterResult.priceUSD)` | 字符串需转数字 |
| **市值 valueUsd** | 计算 | `quantity × priceUsd` |
| **收益率 pnlPct** | 计算 | `(valueUsd − userToken.currentCostBasisUsd) / userToken.currentCostBasisUsd × 100` |
| 24h 涨跌 change24 | `Number(tokenFilterResult.change24) × 100` | 百分比 |
| 成本 costBasisUsd | `userToken.currentCostBasisUsd` | |
| 链 chain / networkId | `tokenFilterResult.token.networkId`（或 `balance.tokenId` 后缀） | 见 §6 |
| 持有起始 holdingSince | `userToken.holdingSince` | |
| 是否计入净值 | `valuation.includeInEquity` | 汇总总资产时按此过滤 |

> ✅ 实测验证：PONS `currentCostBasisUsd=67710.78`，市值≈`$7,063,653.80` →
> `(7063653.80 − 67710.78) / 67710.78 × 100 ≈ 10332%`，与 UI 显示的 **+10,332.11%** 吻合。

**总资产（组合）汇总公式：**
```
positionValueUsd = Σ |valueUsd|   （仅 valuation.includeInEquity == true 的项）
nativeValueUsd   = Σ nativeEvmBalances[].valueUsd（或 amount×price）
perpValueUsd     = hyperliquidPerps.marginSummary.accountValue（无则 0）
portfolioValueUsd = positionValueUsd + nativeValueUsd + perpValueUsd
costBasisUsd      = Σ userToken.currentCostBasisUsd（includeInEquity）
otherPnlUsd       = responseObject.otherPnl
livePerpPnlUsd    = responseObject.livePerpPnl
```

**实测样例（balances[0] = PONS，节选）：**
```json
{
  "balance": { "balance": "10957900000000000000000000", "shiftedBalance": 10957901.42,
    "tokenAddress": "0x39dbed3a2bd333467115de45665cc57f813c4571",
    "tokenId": "0x39dbed3a2bd333467115de45665cc57f813c4571:4663" },
  "tokenFilterResult": { "change24": "0.3174383010724461", "priceUSD": "0.653475515429",
    "marketCap": "653475515", "volume24": "35371018",
    "token": { "address": "0x39dbed...c4571", "decimals": 18, "networkId": 4663,
      "name": "Pons", "symbol": "PONS",
      "info": { "imageSmallUrl": "https://token-media.defined.fi/4663_0x39db...small.png" } } },
  "userToken": { "humanAmountRemaining": 10957901.42, "averageEntryPriceUsd": 0.00617917,
    "currentCostBasisUsd": 67710.78, "totalCostBasisUsd": 67710.78,
    "holdingSince": "2026-07-14T21:00:09.549Z", "wasSwapped": true },
  "activeTrade": { "humanTokenAmount": 10957901.42, "avgEntryPrice": 0.00615984,
    "sumSwapOpen": 10957269.68, "realizedPnlUsd": 0, "closedAt": null, "networkId": 4663 },
  "valuation": { "useLivePrice": true, "includeInEquity": true,
    "includeUnrealizedPnl": true, "includeRealizedPnl": true }
}
```

### 4.2 头寸（开仓/平仓）—— `GET /trades?userId={userId}&orderBy=closedAt&tradeType=both`

**查询参数（必填且取值受限）：**

| 参数 | 必需 | 合法值 | 说明 |
|------|------|--------|------|
| `userId` | 是 | UUID | 目标用户 |
| `orderBy` | 是 | `closedAt`、`realizedPnlUsd` | **传 `createdAt` 会 400** |
| `tradeType` | 是 | `both` | **传 `buy`/`sell` 会 400** |
| `limit` | 否 | 1..100 | 只限制 `closedTrades` 数量（默认 25）；`activeTrades` 始终全量 |

**响应 `responseObject`：**

| 字段 | 类型 | 说明 |
|------|------|------|
| `activeTrades` | array | **未平仓头寸**（`trade.closedAt == null`） |
| `closedTrades` | array | 已平仓头寸（`trade.closedAt != null`） |
| `hasNextPage` | bool | 是否还有更多已平仓 |
| `closedCount` | number | 已平仓总数 |

`activeTrades[i]` / `closedTrades[i]` 是**包装对象**：`{ trade, swaps, transfers, verified, comment, type }`，核心在 **`trade`**：

| `trade` 字段 | 类型 | 说明 |
|--------------|------|------|
| `id` | string | 头寸 ID（swaps 的 `inTradeId/outTradeId` 指向它） |
| `tokenAddress` | string | 代币地址 |
| `networkId` | number | 链 ID（见 §6） |
| `tokenMetadata` | object | `{ symbol★, networkId, currentPrice★, liquidity, imageLargeUrl, thumbhash }` |
| `humanTokenAmount` | number | 当前持有数量（平仓后为 0） |
| `avgEntryPrice` | number\|null | 平均入场价 |
| `avgExitPrice` | number\|null | 平均出场价（平仓后） |
| `totalCostBasis` | number | 成本基础(USD) |
| `unrealizedPnlUsd` | number | 未实现盈亏（仅活跃头寸） |
| `realizedPnlUsd` | number | 已实现盈亏 |
| `sumSwapOpen` / `sumSwapClosed` | number | 买入 / 卖出 累计金额 |
| `sumTransferIn` / `sumTransferOut` | number | 转入 / 转出 数量 |
| `createdAt` / `updatedAt` / `closedAt` | string | 开仓 / 更新 / 平仓时间（`closedAt=null` 表示仍持有） |
| `userAddress` | string | 用户钱包地址 |

**每行头寸的映射：** symbol=`tokenMetadata.symbol`；现价=`tokenMetadata.currentPrice`；数量=`humanTokenAmount`；市值=`humanTokenAmount × currentPrice`；成本=`totalCostBasis`；未实现盈亏=`unrealizedPnlUsd`；状态=`closedAt==null ? 持仓中 : 已平仓`。

**实测样例（activeTrades[0].trade = QQQB）：**
```json
{
  "id": "26252b77-8008-4eb5-86ad-738288e09d41",
  "tokenAddress": "0x205812cdbed920aff76c6580abd681a46d11efc7",
  "networkId": 56,
  "humanTokenAmount": 5.04057,
  "closedAt": null,
  "unrealizedPnlUsd": 6.61881,
  "totalCostBasis": 3620.32,
  "createdAt": "2026-09-04T04:05:45.353Z",
  "updatedAt": "2026-09-04T05:39:43.353Z",
  "tokenMetadata": { "symbol": "QQQB", "networkId": 56, "currentPrice": 719.548705079, "liquidity": 1411774 }
}
```

---

## 5. 步骤三：最近交易列表（Recent Transactions / Swaps）

**接口**：`GET /v2/users/{userId}/swaps`

**查询参数：**

| 参数 | 必需 | 合法值 | 说明 |
|------|------|--------|------|
| `limit` | 否 | 1..100 | 返回条数，**默认 100，最大 100**（`limit=200` → 400） |

> 分页说明：响应含 `hasNextPage`，但实测 `offset`/`page`/`take` **均被忽略**；`limit` 是唯一生效参数。"最近交易"取第一页（≤100 条）即可满足。

**响应 `responseObject`：** `{ "swaps": [ ... ], "hasNextPage": true }`

**`swaps[i]` 字段（注意：没有 symbol，也没有买卖类型字段！）：**

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | string | 交换 ID |
| `createdAt` | string(ISO8601) | 发生时间 |
| `inTokenAddress` | string | **付出**的代币地址 |
| `inHumanAmount` | number | 付出的人类可读数量 |
| `inAmount` | string/number | 付出的原始数量 |
| `humanUsdAmountIn` | number | **付出侧的 USD 价值** ★ |
| `outTokenAddress` | string | **收到**的代币地址 |
| `outHumanAmount` | number | 收到的人类可读数量 |
| `humanUsdAmountOut` | number | **收到侧的 USD 价值** ★ |
| `inNetworkId` / `outNetworkId` | number | 付/收 两侧链 ID |
| `networkId` | number | 主链 ID |
| `inTradeId` | string\|null | 关联的头寸 ID（卖出侧） |
| `outTradeId` | string\|null | 关联的头寸 ID（买入侧） |
| `provider` | string | 路由提供方（如 `RELAY`） |
| `isOffPlatform` / `isCrossmint` | bool | 是否站外 / 跨链铸造 |
| `address` / `recipient` | string | 发起 / 接收 钱包地址 |

### 5.1 关键：如何判定「买入 / 卖出」与「金额」

swaps **不提供**买卖方向与代币符号，需要派生：

**买卖方向**（哪一侧是 USD 稳定币）：
```
若 付出侧是稳定币（inHumanAmount ≈ humanUsdAmountIn，比值∈[0.9,1.11]）→ 买入(BUY) 收到的代币
若 收到侧是稳定币（outHumanAmount ≈ humanUsdAmountOut）             → 卖出(SELL) 付出的代币
```
**金额（UI"金额"列）**：
```
买入：amountUsd = humanUsdAmountIn     （花掉的 USD）
卖出：amountUsd = humanUsdAmountOut    （收到的 USD）
```
**代币符号**：swaps 只有地址，需按 `outTokenAddress`（买入）或 `inTokenAddress`（卖出）去解析：
```
优先：用 inTradeId/outTradeId 到 /trades 结果里按 trade.id 找 tokenMetadata.symbol
其次：用地址到 /balances 的 tokenFilterResult.token.symbol 里找
兜底：调用 /tokenAllowList/detailed 获取全量 地址→symbol 映射
```

### 5.2 关键：列表顺序

**UI"全部交易"直接采用 API 的原始返回顺序，并非按 `createdAt` 排序。**
（实测：相邻多笔卖出时间戳是乱的，但原始顺序与 UI 完全一致。）
→ **不要对 swaps 重新按时间排序**，否则会与 UI 对不上。

### 5.3 实测样例（swaps[0] = 买入 CETS $9,966）

```json
{
  "id": "bb89d106-c61d-4af7-a1d7-1646dd83a140",
  "createdAt": "2026-09-04T04:06:35.603Z",
  "inTokenAddress": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  // USDC(Solana)=付出侧=USD
  "inHumanAmount": 9962.6,
  "humanUsdAmountIn": 9966,          // ← 金额 $9,966.00（买入）
  "outTokenAddress": "0xb0c2ab5af4028461ace3f6e1c33a4ee1404e7777",  // 收到的代币=CETS
  "outHumanAmount": 566522.01,
  "humanUsdAmountOut": 9387.26,
  "inNetworkId": 1399811149, "outNetworkId": 56,
  "inTradeId": null, "outTradeId": "87cfd3ce-3048-4a8c-a3c8-e6bbf3f72cf5",
  "provider": "RELAY"
}
```
→ 付出侧是 USDC（USD），故为 **买入**；金额 = `humanUsdAmountIn = 9966`；代币符号由 `outTradeId`/`outTokenAddress` 解析为 **CETS**。

---

## 6. networkId → 链名映射

| networkId | 链 |
|-----------|----|
| `1` | Ethereum |
| `56` | BSC（BNB Smart Chain） |
| `8453` | Base |
| `42161` | Arbitrum |
| `1399811149`（或 `101`） | Solana |
| `143` / `4663` / `1337` | 其它受支持链（如 PONS 在 `4663`） |

> `x-supported-chains` 建议原样带上浏览器实测值 `1,56,143,4663,8453,1399811149`，以确保返回全部链的持仓/交易，避免漏链。

---

## 7. 完整参考实现（Node.js，用 curl 发请求）

```javascript
// 用法: node fomo.js <HAR路径或token> <profileUrl或handle>
const { execFileSync } = require('child_process');
const BASE = 'https://prod-api.fomo.family';
const CHAINS = '1,56,143,4663,8453,1399811149';
const TOKEN = process.env.FOMO_TOKEN; // 形如 "Bearer eyJ..." 或裸 JWT

function get(path) {
  const args = ['-sS', '--compressed', '--max-time', '30',
    '-H', 'authorization: ' + (/^Bearer/i.test(TOKEN) ? TOKEN : 'Bearer ' + TOKEN),
    '-H', 'x-supported-chains: ' + CHAINS,
    '-H', 'origin: https://fomo.family', '-H', 'referer: https://fomo.family/',
    '-A', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/152.0.0.0 Safari/537.36',
    BASE + path];
  return JSON.parse(execFileSync('curl.exe', args, { encoding: 'utf8', maxBuffer: 1 << 27 }));
}
const STABLE = new Set(['epjfwdd5aufqssqem2qn1xzybapc8g4weggkzwytdt1v']); // USDC(Solana) 等
const num = (v) => Number(v);

// 1) handle -> userId
const handle = (process.argv[2] || 'unipcs').split('/').filter(Boolean).pop();
const user = get('/v2/users/userHandle/' + encodeURIComponent(handle)).responseObject;
const uid = user.id;

// 2) 持仓列表
const bal = get('/v2/users/' + uid + '/balances').responseObject;
const addrToSym = {};
const holdings = bal.balances.map(b => {
  const t = b.tokenFilterResult.token, q = num(b.balance.shiftedBalance), p = num(b.tokenFilterResult.priceUSD);
  const valueUsd = q * p, cost = num(b.userToken.currentCostBasisUsd);
  addrToSym[t.address.toLowerCase()] = t.symbol;
  return { symbol: t.symbol, name: t.name, networkId: t.networkId, quantity: q, priceUsd: p,
    valueUsd, costBasisUsd: cost, pnlPct: cost ? (valueUsd - cost) / cost * 100 : null,
    holdingSince: b.userToken.holdingSince, includeInEquity: b.valuation.includeInEquity };
}).sort((a, b) => b.valueUsd - a.valueUsd);

// 3) 头寸（可选）
const trades = get('/trades?userId=' + uid + '&orderBy=closedAt&tradeType=both').responseObject;
const tradeSym = {}; // tradeId -> symbol
for (const w of [].concat(trades.activeTrades, trades.closedTrades))
  tradeSym[w.trade.id] = w.trade.tokenMetadata.symbol;

// 4) 最近交易列表（保持原始顺序，勿排序）
const swaps = get('/v2/users/' + uid + '/swaps?limit=100').responseObject.swaps;
const txns = swaps.map(s => {
  const inUsd = STABLE.has(s.inTokenAddress.toLowerCase()) ||
    Math.abs(num(s.inHumanAmount) / num(s.humanUsdAmountIn) - 1) < 0.11;
  const buy = inUsd;
  const amount = buy ? num(s.humanUsdAmountIn) : num(s.humanUsdAmountOut);
  const addr = (buy ? s.outTokenAddress : s.inTokenAddress).toLowerCase();
  const symbol = tradeSym[buy ? s.outTradeId : s.inTradeId] || addrToSym[addr] || addr.slice(0, 8);
  return { action: buy ? 'BUY' : 'SELL', symbol, amountUsd: amount, createdAt: s.createdAt };
});

console.log(JSON.stringify({ user: { id: uid, handle: user.userHandle, name: user.displayName },
  holdingsTop: holdings.slice(0, 20), recentTxns: txns.slice(0, 20) }, null, 2));
```

---

## 8. 已验证的样例结果（unipcs，用于自检）

**最近交易列表**（API 原始顺序，前 11 条，应与 UI"全部交易"完全一致）：

| # | 代币 | 操作 | 金额(USD) | createdAt |
|---|------|------|-----------|-----------|
| 1 | CETS | 买入 | 9,966.00 | 2026-09-04T04:06:35.603Z |
| 2 | BNB | 卖出 | 128.95 | 2026-09-04T04:04:21.887Z |
| 3 | QQQB | 卖出 | 124.49 | 2026-09-04T04:04:31.197Z |
| 4 | SPCX | 卖出 | 229.52 | 2026-09-04T04:04:07.188Z |
| 5 | GLD | 卖出 | 389.24 | 2026-09-04T04:04:33.435Z |
| 6 | GMEB | 卖出 | 408.90 | 2026-09-04T04:04:27.661Z |
| 7 | NVDA | 卖出 | 1,179.87 | 2026-09-04T04:03:34.533Z |
| 8 | SPCXB | 卖出 | 5,624.71 | 2026-09-04T04:03:14.536Z |
| 9 | VOXEL | 买入 | 4,996.77 | 2026-09-03T15:16:29.875Z |
| 10 | VOXEL | 买入 | 4,995.16 | 2026-09-03T15:10:10.333Z |
| 11 | QQQB | 卖出 | 74.29 | 2026-09-02T23:25:53.713Z |

> 注：第 4 行 API symbol 为 `SPCX`，UI 可能显示为其名称 `SPACEX`（同币种、同金额、同方向，仅标签差异）。

**持仓 Top（balances，按市值降序，前 6 条应与 UI"持仓"面板顺序一致）：**

| # | 代币 | 持有数量 | 链(networkId) | 收益率* |
|---|------|----------|---------------|---------|
| 1 | PONS | 10,957,901.42 | 4663 | ~10,300%+ |
| 2 | USELESS | 15,905,133.03 | Solana(1399811149) | ~309% |
| 3 | MarsCoin | 24,956,921.02 | BSC(56) | ~207% |
| 4 | Basecat | 20,421,738.80 | Base(8453) | ~95% |
| 5 | DELTA | 20,402,959.69 | 4663 | ~818% |
| 6 | microduck | 11,635,055.60 | 4663 | ~1,090% |

> \* **市值与收益率随实时价格变动**（本表为某次抓取值）；自检时请以**代币符号、顺序、持有数量**为准（这三者稳定），金额/收益率会因行情变化而不同。
>
> ✅ 已实测：本文档 §7 参考实现输出的**持仓符号+顺序+数量**与 UI 完全一致；**最近交易 11/11 精确匹配**。

- 统计：`swapCount=392`、`numTrades=2608`、`activeTrades=161`、`closedTrades=25`、`balances=220` 项、`otherPnl=-40902.81`。

---

## 9. 注意事项 / 常见坑

1. **Token 时效 60 分钟**：过期返回 401；需重新从浏览器/HAR 获取。不要把真实 token 硬编码进代码或提交到仓库。
2. **必须用 curl / 标准 HTTP 客户端**：Node 内置 `fetch`(undici) 可能对该 API 返回异常的 `430`；curl 正常。
3. **`/trades` 的 `orderBy`、`tradeType` 必填且取值受限**：用 `orderBy=closedAt&tradeType=both`，其它值 → 400。
4. **`limit` 上限 100**：`swaps`/`trades` 超过 100 → 400。
5. **swaps 无 symbol、无买卖方向**：必须按 §5.1 派生（USD 侧判方向、地址/tradeId 反查符号）。
6. **swaps 顺序**：保持 API 原始顺序，勿按 `createdAt` 重排（否则与 UI 不一致）。
7. **数字多为字符串**：`priceUSD`、`change24`、`marketCap` 等是字符串，需 `Number()` 转换。
8. **持仓市值/收益率是计算值**：接口不直接给 `valueUsd`，用 `数量 × 现价` 与 `(市值−成本)/成本` 计算。
9. **多链数据**：带全 `x-supported-chains` 以免漏链；`networkId` 用于区分链（§6）。
10. **隐私**：仅抓取公开可见的主页数据；遵守目标站点服务条款与速率限制。
