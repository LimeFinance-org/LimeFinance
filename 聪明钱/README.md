# 聪明钱信号监控（Smart Money Monitor）

基于币安 **trading-signal** Wallet Skill 的链上聪明钱信号工具，含两个模型：

- **S1**：每分钟拉取 BSC / Solana 聪明钱买卖信号，按质量评分排序，达标推送到 Telegram
- **S2**：聪明钱 + 平台策略信号；信号产生后记录开仓价，每 10 秒监控大户/KOL/DEV 持仓变化，
  大幅减仓即平仓，平仓推送引用开仓信号编号并计算收益率

只读监控，**不交易**。

## 数据来源

| Skill | 用途 | 底层 API |
|-------|------|----------|
| `trading-signal` | 聪明钱买卖信号 | `POST https://web3.binance.com/bapi/defi/v1/public/wallet-direct/buw/wallet/web/signal/smart-money/ai` |
| `query-token-audit` | 代币合约安全审计 | `POST https://web3.binance.com/bapi/defi/v1/public/wallet-direct/security/token/audit` |

两个接口均为公开只读接口，无需 API Key。官方 Skill 源码位于本目录
`binance-skills-hub/skills/binance-web3/` 下（已克隆）。

## 快速开始

```powershell
cd 聪明钱

# 每分钟输出 Solana 上评分最高的前 5 条聪明钱买入信号（并推送到 Telegram）
python -m smart_money.cli watch

# Windows PowerShell 中文乱码时改用启动脚本（自动切换 UTF-8）
.\run.ps1 watch

# 单次扫描
python -m smart_money.cli scan --chain CT_501 --min-smart-money 3 --top 5

# 单次扫描（JSON 输出）
python -m smart_money.cli scan --json

# 审计某个代币合约
python -m smart_money.cli audit --chain CT_501 --address <contractAddress>
```

零第三方依赖，仅需 Python 3.10+。

## 命令说明

### `watch` — 持续监控（核心用法）

```
python -m smart_money.cli watch [--config config.json] [--chain CT_501|56] [--interval 60] [--top 5]
```

每轮（默认 60 秒）拉取信号 → 过滤 → 评分 → 输出前 N 名。
若启用 Telegram 推送，每轮额外取评分最高的 1 个信号：达到推送阈值才发到 Telegram，
同一 `signalId` 只推一次（去重记录在 `state/pushed_signals.json`）。

输出示例：

```
1. MEMESTONK   $0.00069798  相对触发价+12.3%  maxGain304%  分数7.5  buy  聪明钱x3  退出率67%  [CT_501]
   现价对比: 触发价$0.00062144 -> 现价$0.00069798 | 标签:DEX Paid,Pumpfun,Smart Money Remove Holdings
   理由: 状态有效(valid); 现价接近触发价(+12.3%); 历史爆发力强(maxGain 304%)
   合约: BCJ9GtvjZMRBctQ33jMkYRD6PHoM4LUrknAa7tuBDgMS
```

### `scan` — 单次扫描

```
python -m smart_money.cli scan [--chain CT_501] [--size 20] [--top 5]
    [--status active,valid] [--direction buy] [--min-smart-money N]
    [--max-exit-rate 70] [--type SMART_MONEY] [--min-score 6] [--json]
```

### `fetch` — 拉取原始信号（按评分排序，调试用）

```
python -m smart_money.cli fetch --chain CT_501 --size 20 [--type SMART_MONEY] [--json]
```

### `audit` — 代币安全审计

```
python -m smart_money.cli audit --chain CT_501 --address <contractAddress> [--json]
```

仅当 `hasResult=true` 且 `isSupported=true` 时风险等级才可信；
`riskLevelEnum` 为 `LOW` / `MEDIUM` / `HIGH`。

## 评分模型（0-10 分）

基准 5 分，按官方质量指标加减：

| 维度 | 加减分 |
|------|--------|
| 状态 `active`/`valid` | +1.0（`timeout` -2.0，`completed` -1.5） |
| `smartMoneyCount` ≥ 5 / ≥ 3 | +1.5 / +0.5（触发地址越多越可靠） |
| `exitRate` ≤ 30 / ≥ 70 | +0.5 / -2.0（≥70 说明聪明钱已退出） |
| 方向 buy / sell | +0.5 / -1.5 |
| 信号类型 `SMART_MONEY` | +0.5 |
| 现价接近触发价（-20% ~ +10%） | +1.0（>+50% 追高 -1.0，<-30% 破位 -1.0） |
| `maxGain` ≥ 100% | +0.5（历史爆发力） |
| 敏感标签（增持/减持） | +0.5 / -1.0 |

## Telegram 推送

`config.json` 中启用后，`watch` 每轮会把评分最高的信号推送到指定群/话题：

```json
{
  "telegram_enabled": true,
  "telegram_bot_url": "https://api.telegram.org/bot<TOKEN>/sendMessage",
  "telegram_chat_id": -1003773679239,
  "telegram_message_thread_id": 230,
  "push_min_score": 7.5,
  "push_min_smart_money": 3
}
```

**推送规则（拿不准就不推）：**

| 条件 | 行为 |
|------|------|
| 最高分 < `push_min_score`（默认 7.5） | 不推送 |
| 聪明钱地址数 < `push_min_smart_money`（默认 3） | 不推送 |
| 同一 `signalId` 已推送过 | 不重复推送 |
| 推送失败（网络/接口错误） | 仅终端报错，不影响下一轮 |

推送消息为纯文本，包含：评分、方向、现价、相对触发价、历史最大涨幅、
聪明钱地址数、退出率、标签、合约地址、评分理由与 DYOR 提示。

## S2 模型：聪明钱 + 平台策略 + 持仓监控平仓

### 运行

```powershell
python -m smart_money.cli s2        # 或 exe: .\smart-money-watch.exe s2
```

### 工作流程

1. **信号发现（每 60 秒）**：拉聪明钱信号（同 S1 评分门槛）+ 币安官方平台策略信号
   （胜率 ≥55%、金狗率 ≥5%），达标即开仓：
   - 分配信号编号 `s2-10001`，记录开仓价（信号触发价）
   - 从代币元数据获取 DEV 创建人地址，记录其持仓
   - 拉取该币聪明钱大户持仓快照
   - 推送开仓消息到 Telegram
2. **持仓监控（每 10 秒）**：拉 tracker 数据（聪明钱 + KOL，5 分钟窗口），
   对比开仓快照：某地址持仓下降 ≥50% 且有卖出笔数 → 平仓
3. **DEV 监控（每 30 秒）**：查创建人钱包持仓，下降 ≥50% → 平仓
4. **平仓推送**：引用开仓信号编号，计算收益率，格式：

```
[平仓 s2-10001] WIN
平仓收益：+123.23%
平仓时间：2026-08-19 05:54
开仓价: $0.00002 -> 平仓价: $0.000045
平仓原因: 89moUG… 持仓下降 100%（15.93M -> 0.0000，卖出 2 笔）
```

### S2 配置（config.json 的 `s2` 段）

| 参数 | 默认 | 说明 |
|------|------|------|
| `scan_interval_seconds` | 30 | 信号扫描间隔 |
| `monitor_interval_seconds` | 5 | 持仓监控间隔（庄家跑得快，需高频检测） |
| `smy_min_score` | 7.5 | 聪明钱信号评分门槛（同 S1） |
| `meme_min_win_rate` | 0.8 | 平台策略最小胜率 |
| `meme_min_golden_rate` | 0.05 | 平台策略最小金狗率 |
| `sell_ratio` | 0.5 | 减仓判定比例（持仓下降 ≥50%） |
| `dev_poll_interval_seconds` | 5 | DEV 持仓轮询间隔 |

## 配置文件

复制 `config.example.json` 为 `config.json`（`watch` 命令会自动读取）：

```json
{
  "chain_id": "CT_501",        // "CT_501"=Solana, "56"=BSC
  "page_size": 20,             // 每轮拉取条数，最大 100
  "interval_seconds": 60,      // 轮询间隔
  "top_n": 5,                  // 每轮输出前 N 名
  "statuses": ["active", "valid"],   // 只看有效信号，过滤 timeout/completed
  "direction": "buy",          // buy=买入信号，sell=卖出信号
  "min_smart_money": 0,        // 最少聪明钱地址数（≥3 更可靠）
  "max_exit_rate": 100,        // 最大退出率（≤70 更稳）
  "signal_types": [],          // 如 ["SMART_MONEY"]；空=全部（含 SMART_KOL）
  "min_score": null,           // 最低评分，如 6.0
  "telegram_enabled": false,   // 是否启用 Telegram 推送
  "telegram_bot_url": "",      // sendMessage 完整地址（含 Bot Token）
  "telegram_chat_id": null,    // 目标群/频道 ID
  "telegram_message_thread_id": null,  // Forum 话题 ID，非话题群留 null
  "push_min_score": 7.5,       // 推送门槛：拿不准不推
  "push_min_smart_money": 3,   // 推送门槛：聪明钱地址数
  "state_file": "state/pushed_signals.json"  // 去重记录文件
}
```

实际运行配置放在 `config.json`（已在 `.gitignore` 中，含 Bot Token 不入库）。

## 信号字段说明

| 字段 | 说明 |
|------|------|
| `alertPrice` / `currentPrice` | 触发价 / 当前价（USD） |
| `priceGapPct` | 现价相对触发价涨跌幅，判断入场时机 |
| `maxGain` | 历史最大涨幅（官方定义：字符串小数 ×100 = 百分比） |
| `exitRate` | 聪明钱退出比例（%），高 = 机会已过 |
| `smartMoneyCount` | 触发的聪明钱地址数，高 = 信号更可靠 |
| `direction` | `buy` 买入 / `sell` 卖出 |
| `status` | `active`/`valid` 有效，`timeout` 超时，`completed` 结束 |
| `tags` | 分类标签：社交事件、发射平台（Pumpfun 等）、敏感事件（聪明钱增/减持）、洗盘行为 |

## 目录结构

```
聪明钱/
├── binance-skills-hub/          # 币安官方 Skills Hub（trading-signal 等 SKILL.md 与 CLI）
├── smart_money/
│   ├── __init__.py
│   ├── client.py                # 聪明钱信号 + 代币审计 API 客户端（零依赖）
│   ├── models.py                # 信号解析、价格比对、质量评分
│   ├── monitor.py               # S1：每分钟轮询，评分最高达阈值则推送
│   ├── notify.py                # Telegram 推送 + 推送去重
│   ├── s2_client.py             # S2：平台策略/tracker/元数据/钱包持仓 API
│   ├── s2_engine.py             # S2：信号发现 + 持仓监控 + 平仓判定
│   └── cli.py                   # 命令行入口（watch/scan/fetch/audit/s2）
├── config.example.json          # 配置模板（占位符）
├── config.json                  # 实际配置（含 Bot Token，不入库）
├── .gitignore
└── run.ps1                      # Windows 启动脚本（自动切换 UTF-8 控制台）
```

## ⚠️ 风险提示

信号仅供参考，不构成投资建议。审计为时点快照，项目方可事后修改合约或撤池，
请自行做好研究（DYOR）。
