# 实时移动止盈止损系统

## 项目概述

本程序用于 Binance U 本位永续合约（USDⓈ-M Futures），自动为持仓挂**移动止盈单**和**止损条件单**。

### 核心功能

| 功能 | 说明 |
|------|------|
| **移动止盈** | TRAILING_STOP_MARKET，激活后追踪最高价，回调指定比例时自动市价平仓 |
| **止损条件单** | STOP_MARKET，价格达到止损价时自动触发全平仓 |
| **自动撤销** | 仓位变化（加仓/减仓/平仓）时自动撤销旧订单 |
| **自动重新下单** | 仓位变化后，根据最新均价重新挂单 |

---

## 配置文件

**文件：** `config.json`

```json
{
  "api_key": "YOUR_API_KEY",
  "secret_key": "YOUR_SECRET_KEY",
  "activate_profit_pct": 3,
  "callback_rate_pct": 1,
  "stop_loss_pct": 10,
  "base_url": "https://fapi.binance.com"
}
```

### 配置参数说明

| 参数 | 类型 | 说明 | 默认值 |
|------|------|------|--------|
| `api_key` | string | Binance API Key | **必填** |
| `secret_key` | string | Binance Secret Key | **必填** |
| `activate_profit_pct` | float64 | 移动止盈激活盈利百分比（非BTC/ETH） | 3 |
| `callback_rate_pct` | float64 | 移动止盈回调比例（非BTC/ETH） | 1 |
| `stop_loss_pct` | float64 | 止损触发百分比（非BTC/ETH） | 10 |
| `base_url` | string | Binance API 地址 | https://fapi.binance.com |

### 特殊币种参数（写死）

| 币种 | 激活止盈 | 回调比例 | 止损比例 |
|------|---------|---------|---------|
| BTCUSDT | ±0.5% | 0.1% | 1% |
| ETHUSDT | ±0.5% | 0.1% | 1% |

---

## Binance API 接口

### 1. 获取服务器时间

**接口：** `GET /fapi/v1/time`

**说明：** 获取 Binance 服务器时间，用于生成请求签名

**参数：** 无（公开接口）

**响应：**
```json
{
  "serverTime": 1779463376640
}
```

---

### 2. 获取交易对精度信息

**接口：** `GET /fapi/v1/exchangeInfo`

**说明：** 获取所有交易对的精度信息，用于价格截取

**参数：** 无（公开接口）

**响应：**
```json
{
  "symbols": [
    {
      "symbol": "BTCUSDT",
      "pricePrecision": 2,
      "filters": [...]
    }
  ]
}
```

**用途：**
- `pricePrecision`：价格小数位数，用于截取激活价格和止损触发价格的精度

---

### 3. 获取持仓信息

**接口：** `GET /fapi/v3/positionRisk`

**说明：** 获取当前所有持仓信息

**参数：**

| 参数 | 必填 | 说明 |
|------|------|------|
| timestamp | ✅ | 时间戳（毫秒） |
| recvWindow | ✅ | 响应超时时间，建议 5000 |
| signature | ✅ | HMAC SHA256 签名 |

**响应：**
```json
[
  {
    "symbol": "BTCUSDT",
    "positionSide": "LONG",
    "positionAmt": "0.100",
    "entryPrice": "45000.00",
    "markPrice": "45500.00",
    "unRealizedProfit": "50.00",
    "leverage": "10"
  }
]
```

**用途：**
- `symbol`：交易对
- `positionSide`：持仓方向（LONG/SHORT）
- `positionAmt`：持仓数量
- `entryPrice`：持仓均价
- `markPrice`：标记价格

---

### 4. 下移动止盈单（Algo Order）

**接口：** `POST /fapi/v1/algoOrder`

**说明：** 下移动止损条件单，激活后追踪最高价

**参数：**

| 参数 | 必填 | 值示例 | 说明 |
|------|------|--------|------|
| symbol | ✅ | BTCUSDT | 交易对 |
| side | ✅ | SELL/BUY | 方向（SELL平多，BUY平空） |
| positionSide | ✅ | LONG/SHORT | 持仓方向 |
| type | ✅ | TRAILING_STOP_MARKET | 订单类型 |
| algoType | ✅ | CONDITIONAL | 算法类型 |
| quantity | ✅ | 0.100 | 数量 |
| activateprice | ✅ | 45000.00 | 激活价格 |
| callbackRate | ✅ | 0.1 | 回调比例 |
| timestamp | ✅ | 1779463376640 | 时间戳 |
| recvWindow | ✅ | 5000 | 响应超时 |
| signature | ✅ | xxx | 签名 |

**参数计算逻辑：**

| 币种 | 方向 | activateprice | callbackRate |
|------|------|---------------|--------------|
| BTC/ETH | LONG | 均价 × 1.005 | 0.1 |
| BTC/ETH | SHORT | 均价 × 0.995 | 0.1 |
| 其他 | LONG | 均价 × (1 + activate_profit_pct/100) | callback_rate_pct |
| 其他 | SHORT | 均价 × (1 - activate_profit_pct/100) | callback_rate_pct |

**工作流程：**
1. 价格达到 `activateprice` 时激活
2. 激活后追踪最高价（做多）或最低价（做空）
3. 当最新价偏离最高价超过 `callbackRate` 时，自动市价平仓

**激活价格精度：** 根据 `exchangeInfo` 中 `pricePrecision` 截取

**示例请求：**
```
POST https://fapi.binance.com/fapi/v1/algoOrder?
  symbol=ETHUSDT
  &side=SELL
  &positionSide=LONG
  &type=TRAILING_STOP_MARKET
  &algoType=CONDITIONAL
  &quantity=0.100
  &activateprice=0.0453406
  &callbackRate=0.1
  &recvWindow=5000
  &timestamp=1779463376640
  &signature=xxx
```

**成功响应：**
```json
{
  "algoId": 1000001726271768,
  "clientAlgoId": "k7thOm1ybAKRoPIgfGzOOu",
  "algoType": "CONDITIONAL",
  "orderType": "TRAILING_STOP_MARKET",
  "symbol": "ETHUSDT",
  "side": "SELL",
  "positionSide": "LONG",
  "quantity": "0.100",
  "algoStatus": "NEW",
  "activatePrice": "0.0453406",
  "callbackRate": "0.10"
}
```

**错误处理：**
- `-2021`：订单会立即触发（当前价格已超过激活价）
  - 处理：获取当前标记价格，根据最新价重新计算激活价并重试

---

### 5. 下止损条件单（STOP_MARKET）

**接口：** `POST /fapi/v1/algoOrder`

**说明：** 下止损条件单，价格达到触发价时自动全平仓

**参数：**

| 参数 | 必填 | 值示例 | 说明 |
|------|------|--------|------|
| symbol | ✅ | BTCUSDT | 交易对 |
| side | ✅ | SELL/BUY | 方向 |
| positionSide | ✅ | LONG/SHORT | 持仓方向 |
| type | ✅ | STOP_MARKET | 订单类型 |
| algoType | ✅ | CONDITIONAL | 算法类型 |
| triggerPrice | ✅ | 40500.00 | 触发价格 |
| closePosition | ✅ | true | 触发后全平仓 |
| timestamp | ✅ | 1779463376640 | 时间戳 |
| recvWindow | ✅ | 5000 | 响应超时 |
| signature | ✅ | xxx | 签名 |

**触发价格计算：**

| 币种 | 方向 | triggerPrice |
|------|------|-------------|
| BTC/ETH | LONG | 均价 × 0.99 |
| BTC/ETH | SHORT | 均价 × 1.01 |
| 其他 | LONG | 均价 × (1 - stop_loss_pct/100) |
| 其他 | SHORT | 均价 × (1 + stop_loss_pct/100) |

**触发价格精度：** 根据 `exchangeInfo` 中 `pricePrecision` 截取

**示例请求：**
```
POST https://fapi.binance.com/fapi/v1/algoOrder?
  symbol=ETHUSDT
  &side=SELL
  &positionSide=LONG
  &type=STOP_MARKET
  &algoType=CONDITIONAL
  &triggerPrice=4.04876
  &closePosition=true
  &recvWindow=5000
  &timestamp=1779463376640
  &signature=xxx
```

**成功响应：**
```json
{
  "algoId": 1000001726271770,
  "algoType": "CONDITIONAL",
  "orderType": "STOP_MARKET",
  "symbol": "ETHUSDT",
  "side": "SELL",
  "positionSide": "LONG",
  "triggerPrice": "4.04876",
  "algoStatus": "NEW",
  "closePosition": true
}
```

---

### 6. 撤销所有条件单

**接口：** `DELETE /fapi/v1/algoOpenOrders`

**说明：** 撤销指定交易对下所有未触发的条件单

**参数：**

| 参数 | 必填 | 说明 |
|------|------|------|
| symbol | ✅ | 交易对 |
| timestamp | ✅ | 时间戳 |
| recvWindow | ✅ | 响应超时 |
| signature | ✅ | 签名 |

**示例请求：**
```
DELETE https://fapi.binance.com/fapi/v1/algoOpenOrders?
  symbol=ETHUSDT
  &recvWindow=5000
  &timestamp=1779463376640
  &signature=xxx
```

**成功响应：**
```json
{
  "code": 200,
  "msg": "success"
}
```

---

### 7. 获取标记价格

**接口：** `GET /fapi/v1/premiumIndex`

**说明：** 获取交易对的当前标记价格

**参数：**

| 参数 | 必填 | 说明 |
|------|------|------|
| symbol | ✅ | 交易对 |
| timestamp | ✅ | 时间戳 |
| recvWindow | ✅ | 响应超时 |
| signature | ✅ | 签名 |

**响应：**
```json
{
  "symbol": "BTCUSDT",
  "markPrice": "45500.00"
}
```

**用途：**
- 用于 `-2021` 错误重试时获取最新价格

---

## 业务流程

### 主循环

```
┌─────────────────────────────────────────────────────────┐
│                      主循环（每秒5次）                      │
└─────────────────────────────────────────────────────────┘
                           │
                           ▼
              ┌────────────────────────┐
              │   获取当前持仓列表        │
              └────────────────────────┘
                           │
                           ▼
         ┌─────────────────────────────────┐
         │ 遍历每个持仓                      │
         └─────────────────────────────────┘
                           │
              ┌─────────────┴─────────────┐
              ▼                           ▼
      ┌──────────────┐           ┌──────────────┐
      │ 缓存中不存在？ │           │  缓存中存在？  │
      └──────────────┘           └──────────────┘
              │                           │
              ▼                           ▼
      ┌──────────────┐           ┌──────────────────┐
      │  新仓位      │           │ 数量有变化？     │
      └──────────────┘           └──────────────────┘
              │                           │
              │                           ├─ YES ─→ 撤销旧单 → 重新下单
              │                           │
              │                           └─ NO  ─→ 跳过
              ▼
      ┌──────────────────┐
      │ 同时挂两个条件单   │
      ├──────────────────┤
      │ 1. 移动止盈单    │
      │ 2. 止损条件单    │
      └──────────────────┘
              │
              ▼
      ┌──────────────────┐
      │ 都成功？         │
      ├──────────────────┤
      │ YES → 记录缓存   │
      │ NO  → 10秒冷却   │
      └──────────────────┘
```

### 新仓位处理

```
🆕 新仓位检测到
        │
        ▼
┌───────────────────────────┐
│ 同时下两个条件单            │
├───────────────────────────┤
│ 1. placeTrailingStop()   │ ← 移动止盈
│ 2. placeStopLoss()        │ ← 止损条件单
└───────────────────────────┘
        │
        ▼
┌───────────────────────────┐
│ 都成功？                  │
├───────────────────────────┤
│ YES → 记录缓存            │
│     (trailingAlgoId,     │
│      stopAlgoId,         │
│      positionAmt)        │
│                          │
│ NO  → 10秒冷却避免重复    │
└───────────────────────────┘
```

### 仓位变化处理

```
🔄 检测到仓位数量变化
        │
        ├─────────────────────────────┐
        ▼                             ▼
┌───────────────────┐       ┌───────────────────┐
│ 撤销旧条件单       │       │ 撤销旧条件单       │
│ cancelAlgoOrder() │       │ cancelAlgoOrder() │
└───────────────────┘       └───────────────────┘
        │
        ├─────────────────────────────┐
        ▼                             ▼
┌───────────────────┐       ┌───────────────────┐
│ 数量 > 0          │       │ 数量 = 0          │
│ (加仓/减仓)        │       │ (完全平仓)         │
└───────────────────┘       └───────────────────┘
        │                             │
        ▼                             ▼
┌───────────────────┐       ┌───────────────────┐
│ 重新下单两个条件单  │       │ 删除缓存           │
└───────────────────┘       └───────────────────┘
        │                             │
        └─────────────┬───────────────┘
                      ▼
              ┌───────────────┐
              │  更新缓存      │
              └───────────────┘
```

### 缓存清理

```
定期检查缓存中的订单
        │
        ▼
┌───────────────────────────────┐
│ 持仓已不存在 & 缓存中有algoId │
└───────────────────────────────┘
        │
        ▼
┌───────────────────────────────┐
│ 撤销条件单 & 删除缓存          │
└───────────────────────────────┘
```

---

## 缓存结构

### PositionCache

```go
type PositionCache struct {
    TrailingAlgoId int64   // 移动止盈 algoId
    StopAlgoId     int64   // 止损 algoId
    PositionAmt    float64 // 下单时的仓位数量
}
```

### TrailingCache

```go
type TrailingCache struct {
    placed map[string]*PositionCache // key = "symbol_positionSide"
}
```

**缓存 Key 格式：** `SYMBOL_SIDE`，如 `ETHUSDT_LONG`

---

## 错误处理

### 下单失败冷却机制

```go
failedCooldown := make(map[string]time.Time)

// 检测到下单失败时记录冷却时间
failedCooldown[key] = time.Now()

// 下单前检查冷却
if t, ok := failedCooldown[key]; ok {
    if time.Since(t) < 10*time.Second {
        continue // 跳过，避免重复下单
    }
}
```

### 立即触发错误（-2021）

```go
// Binance返回 -2021 错误
if code == -2021 {
    // 获取当前标记价格
    markPrice, _ := getMarkPrice(symbol)

    // 根据最新价格重新计算激活价
    activatePrice = markPrice * (1 + activatePct/100)

    // 重新提交订单
    placeTrailingStop(...)
}
```

---

## 日志输出

| 日志 | 说明 |
|------|------|
| `🚀` | 程序启动信息 |
| `📊` | 精度缓存更新 |
| `✅` | 操作成功（移动止损成功、止损成功、取消成功） |
| `🆕` | 新仓位检测到 |
| `🔄` | 仓位变化 |
| `📤` | 仓位关闭 |
| `🔍` | API 请求（包含完整 URL） |
| `📦` | Binance 响应 |
| `⚠️` | 警告（失败、重试、取消失败） |
| `❌` | 错误（下单失败） |

---

## 使用说明

### 1. 配置文件

创建或编辑 `config.json`，填入 Binance API Key：

```json
{
  "api_key": "YOUR_API_KEY",
  "secret_key": "YOUR_SECRET_KEY",
  "activate_profit_pct": 3,
  "callback_rate_pct": 1,
  "stop_loss_pct": 10,
  "base_url": "https://fapi.binance.com"
}
```

### 2. 运行程序

```bash
go run win.go
# 或
./移动止盈止损.exe
```

### 3. 查看日志

程序运行后会输出实时日志：

```
2026/05/22 23:35:45 ✅ 精度缓存已更新，共 741 个交易对
2026/05/22 23:35:45 🆕 [新仓位] ETHUSDT LONG | 均价:2284.53 | 盈亏:0.25%
2026/05/22 23:35:45 ✅ [移动止损成功] ETHUSDT LONG | 激活价:2353.07 | 回调:0.1% | AlgoID:1000001726271768
2026/05/22 23:35:45 ✅ [止损成功] ETHUSDT LONG | 触发价:2261.68 | AlgoID:1000001726271770
```

---

## 注意事项

1. **API Key 权限**：需要开启合约交易权限和读取权限
2. **持仓模式**：仅支持双向持仓模式（One-Way Mode）
3. **冷却机制**：下单失败后 10 秒内不会重试
4. **精度缓存**：每 10 分钟自动刷新精度信息
5. **网络延迟**：使用 Binance 服务器时间戳
