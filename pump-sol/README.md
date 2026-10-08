# LimeFinance SOL 仓位检测

这是一个 Solana 钱包仓位扫描器，并提供只读报价、未签名交易构建测试和显式启用的实盘自动卖出程序。扫描与普通监控默认不会签名或广播；`LimeFinanceMonitorLive.exe` 是实盘版本。

它会读取：

- 原生 SOL 余额；
- SPL Token Program 下的代币账户；
- Token-2022 Program 下的代币账户；
- 可选的 Jupiter Price API USD 估值。
- Binance Web3 动态行情价格；Pump.fun 代币也会保留 Pump.fun 和 Jupiter 价格供对照。
- 代币名称、符号、launchpad、流动性、持有人数和部分风险标签；
- 当前 Token 账户的历史活动、首次收到时间、最后活动时间、交易签名及转入/转出方向。

## 安装

在 PowerShell 中执行：

```powershell
cd C:\Users\baby\Desktop\LimeFinance\pump-sol
npm install
```

## 配置

编辑 `config.local.json`。它已被 `.gitignore` 忽略，不应提交到 Git。

最安全的只读配置是只填写公开地址：

```json
{
  "network": "mainnet-beta",
  "rpcUrl": "https://api.mainnet-beta.solana.com",
  "commitment": "confirmed",
  "walletAddress": "你的钱包公开地址",
  "keypairPath": "",
  "privateKeyBase58": "",
  "includePrices": true,
  "priceSource": "binance",
  "includeZeroBalances": false,
  "jupiterApiKey": ""
}
```

交易和自动监控参数可以放在同一个本地配置中：

```json
{
  "trade": {
    "slippageBps": 2000,
    "priorityLevel": "veryHigh",
    "maxPriorityFeeLamports": 10000000
  },
  "monitor": {
    "enabled": false,
    "profitTargetUsd": 30,
    "issuanceCostBudgetUsd": 8,
    "dryRun": true,
    "logPath": "monitor.log",
    "statePath": "monitor-state.json"
  }
}
```

当前配置含义是 20% 滑点（2000 bps），Jupiter `veryHigh` 优先级并把单笔优先费限制在最多 0.01 SOL；实际优先费由 Jupiter 动态估算，不会默认每笔都烧满上限。20% 是很激进的成交保护范围，触发判断使用报价返回的最低可执行输出。

也可以配置本机 Solana CLI keypair 文件：

```json
{
  "walletAddress": "你的钱包公开地址",
  "keypairPath": "C:/Users/baby/.config/solana/id.json"
}
```

如果确实需要把 Base58 私钥放入配置，只能放在本机的 `config.local.json` 中，并确保文件权限和备份安全：

```json
{
  "walletAddress": "你的钱包公开地址",
  "privateKeyBase58": "你的 Base58 私钥"
}
```

程序只用私钥推导公开地址并做一致性校验，不会把私钥写入输出、报告或日志。不要把私钥粘贴到对话、提交到 Git，或使用从聊天记录复制的私钥。

如果同时填写 `walletAddress` 和 `keypairPath`/`privateKeyBase58`，两者不一致时程序会直接停止。

## 扫描

```powershell
npm run scan
```

JSON 输出：

```powershell
npm run scan -- --json
```

跳过价格请求：

```powershell
npm run scan -- --no-prices
```

跳过历史交易解析：

```powershell
npm run scan -- --no-history
```

指定配置文件：

```powershell
npm run scan -- --config C:/path/to/config.json
```

## RPC 与价格

默认使用 Solana 官方 RPC；如果遇到限流，建议在本地配置一个可信 RPC 提供商的 URL。余额读取基于 Solana 的 `getBalance` 和 `getTokenAccountsByOwner`。

价格会同时查询 Jupiter、Pump.fun 和 Binance Web3（主币 SOL 也会查询），并在 JSON 中保留 `jupiterUsdPrice`、`pumpfunUsdPrice`、`binanceUsdPrice` 供对照。没有填写 Jupiter API key 时会以无 API key 模式尝试请求；如果请求失败，余额仍会正常显示。生产环境建议把 Jupiter API key 放在环境变量 `JUPITER_API_KEY`，不要写进仓库。

`priceSource` 可以是 `binance`、`pumpfun` 或 `jupiter`。当前配置为 `binance`，会使用 Binance Web3 动态接口的 `price` 字段作为主显示价格；这与币安 Web3 页面使用的行情口径一致。网页和脚本如果不是同一时刻请求，仍可能出现小幅变化。

历史时间来自 Solana 交易的 `blockTime`。程序会把“余额增加”标记为首次收到/转入，并只在交易指令或日志出现 swap 证据时标记为疑似交易；普通 Token-2022 `TransferChecked` 会保持为转账，不会被误报为买入。历史扫描默认每个 Token 账户最多读取 100 笔签名，可通过 `historyLimit` 调大到最多 1000 笔。

链上可以可靠读取余额、mint、decimals、账户、交易签名、slot、blockTime、转入/转出和部分指令信息；通常不能仅凭当前余额可靠恢复真实买入成本、历史成交价、已实现盈亏或把每次转入准确证明为买入。要计算成本和 PnL，需要进一步解析 swap 交易并保存或调用历史价格数据。

## 验证

```powershell
npm run check
npm test
```

## 交易接口安全测试

默认用 `0.001 SOL` 询价兑换 Tibo。报价接口是只读的；`trade:test` 还会请求 Jupiter 生成一笔未签名的交易，用于检查路由、交易序列化和参数是否可用，但不会签名、发送或广播。

```powershell
npm run trade:quote -- --output-mint G8zCTV5eExTph9FXEGnSx829D2LE7q4Yhaggu7PWpump --amount-raw 1000000
npm run trade:test -- --user-public-key HfStJCcYopzKSj4jTjbMUAFPsfTqnqjaGJMCjR1CA8mY
```

真实卖出命令必须通过 `--input-mint` 明确指定目标代币，并卖出该 mint 的全部余额；必须明确指定滑点并传入确认标记。执行前会重新扫描余额、检查目标 mint、检查 keypair 和 SOL 基础费余额，并让 Jupiter 重新报价和模拟。

```powershell
npm run sell-all -- --input-mint <目标mint> --slippage-bps 2000 --max-priority-fee-lamports 10000000 --confirm-sell-all
```

这条命令会签名并广播主网交易，只有在用户明确确认后才能运行。不要把私钥粘贴到对话中。

## Pump.fun 自动监控

启动监控前建议先用单轮 dry-run 验证：

```powershell
npm run monitor -- --once
```

持续 dry-run 监控：

```powershell
npm run monitor
```

也可以使用打包后的 Windows 程序。exe 不包含私钥，建议从项目目录指定现有配置：

```powershell
.\release\LimeFinanceMonitor.exe --config .\config.local.json
```

只运行一轮验证：

```powershell
.\release\LimeFinanceMonitor.exe --once --config .\config.local.json
```

它启动时先从链上读取当前所有非零代币 mint 作为基线，然后建立 SPL Token 与 Token-2022 的 WebSocket 账户订阅；新币出现前固定每 1000ms 检查一次实时订阅缓存，并且每秒在窗口和 `monitor.log` 输出检测结果，不再每秒重复发起两次钱包 RPC 查询。程序每 10 秒做一次低频 RPC 补扫，用于弥补 WebSocket 短暂断线，同时避免公共 RPC 被高频轮询。发现第一个新代币后，停止检测新的持仓，固定每 1200ms 重新报价和监控这个代币（约 50 次/分钟），给 Jupiter Free 1 RPS 限频以及最终报价、成交请求留出余量。这两个主要间隔写在程序内部，不读取配置文件。实盘版要求配置 `jupiterApiKey`。达到阈值、实盘卖出成功或余额消失后结束本次监控。新出现的代币直接进入监控，不再查询或判断 Pump.fun `creator`。触发卖出前会重新读取链上余额。触发口径是“最低可执行卖出所得 - 已记录初始买入成本 ≥ 30U”，发币成本预算 8U 只用于估算净利润，因此达到阈值时估算净利润可能约为 22U。首次发现的新代币初始买入成本默认为 0，若该代币还发生过外部买入，需先补录成本，不能把这项估算当成精确会计成本。锁定新币后会把目标写入 `monitor-state.json`；如果程序意外退出，下一次以相同模式启动会继续监控这个未卖出的目标。

只有明确提供以下参数才会启用实盘自动卖出：

```powershell
npm run monitor -- --live --confirm-auto-sell
```

另外提供了单独的实盘 exe：[LimeFinanceMonitorLive.exe](<C:/Users/baby/Desktop/LimeFinance/pump-sol/release/LimeFinanceMonitorLive.exe>)。双击它会直接启动实盘自动卖出，不再等待命令行确认；必须把 `config.local.json` 安全地放在 exe 同目录，否则程序会直接退出。原来的 `LimeFinanceMonitor.exe` 仍然是 dry-run。

当前发布目录中的 `LimeFinanceMonitorLive.exe` 就是 Windows Server 2012 兼容版。该文件把 Node 16 运行时和程序合并为单个 exe，并通过兼容层提供 API 请求能力；它不内置私钥，必须与 `config.local.json` 放在同一目录。Node 16 已停止官方维护，生产环境建议升级操作系统后再改用更新运行时。

实盘模式会重新读取余额、重新报价、检查 Jupiter 模拟结果，然后签名并广播；成功后会写入 `monitor-state.json`，避免重复卖出。文件已被 Git 忽略，不包含私钥。

监控过程会同时输出到终端，并追加写入同目录的 `monitor.log`；未捕获的致命异常会写入 `monitor-crash.log`，普通启动失败也会写入 `monitor-startup-error.log`。这些日志不会主动记录私钥。
