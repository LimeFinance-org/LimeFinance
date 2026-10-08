# LimeFinance Binance dry-run

这是长期交易系统的可恢复骨架：读取币安 U 本位合约的官方公开行情和多空/资金费率/OI 扩展数据，计算多周期趋势与因子共振信号，并把市场快照、信号和异常写入 JSONL。配置启用只读凭据后，还会对账户、持仓、挂单和交易规则做对账；实盘变更仍由显式执行门控保护。

## 安全边界

- `config.json` 只作为本地私密配置使用，已在本目录 `.gitignore` 中排除；不要把密钥粘贴到日志、命令行参数或版本库。
- 更安全的方式是通过进程环境注入 `BINANCE_API_KEY` 与 `BINANCE_API_SECRET`；两者必须同时设置，且会优先于文件字段。
- 示例配置默认保持 `dryRun: true`；主网配置必须显式使用实盘三重闸门，缺失或无效配置不会自动进入实盘。
- `--public-only` 会完全跳过本地配置文件和凭据，只访问公开行情接口，适合先验证数据链路。
- 如果要在 dry-run 下读取自己的账户/持仓，把配置中的 `enablePrivateReadOnly` 设为 `true`；这只允许签名 GET，不会下单。
- 实盘还需要 `dryRun: false`、`allowLiveTrading: true`，并在进程环境中显式设置 `LIME_BINANCE_LIVE_CONFIRM=I_UNDERSTAND_LIVE_TRADING`。没有这三个条件，执行器只会拒绝变更请求。
- `maxPositionAgeSeconds` 可配置超时平仓；默认 `0` 表示关闭，开启后只对本地已认领的仓位执行，未知仓位仍需人工核对。
- 主动退出不再只等到相反方向信号：交易所侧止损/止盈始终先行；当多周期信号变为 `FLAT`，或同方向信号强度跌破开仓门槛，且浮动盈亏超过手续费/滑点缓冲时，系统会提前提交市价平仓锁定利润。浮动盈亏低于缓冲时不会因短暂走弱强行平仓。
- `dailyReturnTargetPct` 仅用于绩效记录（`1.0` 代表 100%），不会提高杠杆、放宽止损或覆盖熔断；收益目标不能被系统保证。
- 每轮私有对账会核对受管仓位的交易所侧止损和止盈；缺失时只补挂对应保护单，无法确认时冻结新开仓。
- 条件止损/止盈使用 Binance 官方 Algo Order API（`/fapi/v1/algoOrder` 与 `/fapi/v1/openAlgoOrders`），普通 `openOrders` 不包含这类保护单；保护单查询失败时本轮不会重复补挂。
- `maxConcurrentPositions` 为正数时是同时持仓硬上限；设为 `0`（当前主网示例）表示不按数量截断，但同一交易对不会重复加仓，且每单名义金额在 `minEntryNotional`（30 USDT）到 `maxEntryNotional`（60 USDT）之间。主网的 `marginRatioOnlySizing` 模式按可用保证金×杠杆和信号密度分配金额，不用累计回撤或账户权益比例作为新开仓熔断；交易规则、保证金率和交易所保护单仍是硬约束。
- 保证金率达到 `marginRatioOpenCutoffPct`（18%）及以上立即停止新开仓，严格低于 `marginRatioResumePct`（主网示例同为 18%）才恢复；已有仓位仍继续执行退出和保护单管理。
- 主网示例的 `marginRatioOnlySizing` 已开启：名义金额按可用保证金×杠杆预算，并按当前距离 18% 的余量动态缩放每轮预算，受 30–60 USDT 单笔区间和同轮已预留金额限制；日实现盈亏仅用于审计与学习，不作为新开仓熔断条件。该模式风险较高，不代表收益保证。
- `signalCountReference`/`signalCountMinScale` 控制本轮信号密度对单笔预算的影响：可执行信号不超过参考数时优先使用较大的单笔金额，信号拥挤时按比例缩小并共享同轮预算；最终仍以 30–60 USDT、动态止损损失上限、同轮累计风险和账户其他硬约束为准。
- `symbolUniverseMode: "ALL_USDT_PERPETUAL"` 会用官方 `exchangeInfo` 筛选 U 本位永续，再用全市场 24h `quoteVolume` 严格过滤；`universeBatchSize` 控制每轮扫描批次，完整市场按批次轮换，避免一次循环请求风暴。当前符合条件的交易对不超过 500 个时，批次 500 可一轮覆盖；若实测行情耗时超过 60 秒，可降为 50，让全池在约三轮内覆盖。
- 杠杆分层通过签名的 `/fapi/v1/leverageBracket` 全量查询并按动态交易对刷新周期缓存（通常每小时一次）；它不是每轮逐币请求，也不把 `exchangeInfo` 中的基础交易规则误当成账户杠杆分层。
- 未公开 `/bapi` 接口暂未启用；仓库中没有提示词引用的逆向报告，不能在没有契约和 schema 校验的情况下猜测参数。

## 运行

在本目录执行：

```powershell
python -m binance_bot --public-only --once --symbol BTCUSDT
```

也可以用 [run.ps1](C:/Users/baby/Desktop/LimeFinance/codex-binance/run.ps1) 启动：

```powershell
.\run.ps1 -PublicOnly -Once -Symbol BTCUSDT
```

指定安全配置或执行预检：

```powershell
.\run.ps1 -Config .\config.example.json -Preflight
```

测试网/模拟环境使用 [config.testnet.example.json](C:/Users/baby/Desktop/LimeFinance/codex-binance/config.testnet.example.json)，不要把它改成主网地址；注入测试网专用密钥后先保持 `dryRun: true` 做只读长跑。

全 U 本位动态交易对池示例（只扫描 24h quoteVolume 严格大于 1,000 万 USDT 的永续合约）：

```json
{
  "symbolUniverseMode": "ALL_USDT_PERPETUAL",
  "universeQuoteVolumeMin": 10000000,
  "universeRefreshSeconds": 3600,
  "universeBatchSize": 500,
  "marketDataWorkers": 20,
  "collectExtendedPublicData": false
}
```

动态模式仍会把全部 U 本位永续纳入持仓对账范围；主网示例用 500 的批量值，一轮覆盖当前全部符合阈值的候选（实际数量不足时按实际数量），成交额候选池每小时刷新一次。若公开行情请求耗时超过循环周期，应降低该值或增加轮询间隔。

`marketDataWorkers` 只控制公开行情请求的受控并发，不改变总请求权重；主网示例使用 20 路并发以覆盖约百个候选，若接口出现 429/5xx，应降低该值。

止盈止损不是单一固定百分比：`adaptiveStopsEnabled` 会从指定周期的 ATR 波动率计算动态距离；`stopLossPct`/`takeProfitPct` 是最低保护距离，`maxAdaptive*Pct` 是硬上限，仓位大小会按实际动态止损距离重新计算。自适应上下文或行情数据不可用时回退到固定下限，并禁止越过风控上限。

`continuousLearningEnabled` 开启的是可审计的受限反馈学习：系统从 JSONL 中寻找已提交的机器人平仓，并等待同日已实现盈亏到账后形成样本；样本不足时完全保持配置基线。近期结果恶化时只会提高最低信号门槛、降低下一轮分配倍率，盈利时也不会把门槛降到基线以下或放大风险；不会自动修改杠杆、止损上限、保证金熔断或交易所保护单。它是统计反馈控制，不是不可审计的自修改 AI 模型。

持续每 60 秒扫描：

```powershell
python -m binance_bot --public-only
```

使用经过轮换的密钥做签名只读 dry-run：

```powershell
python -m binance_bot --config .\config.example.json --private-readonly --once
```

这要求 `dryRun: true`，并且 API Key 只授予读取账户/行情所需权限。更方便的交互式方式是：

```powershell
.\private-preflight.ps1 -Config .\config.example.json
```

脚本只把凭据放在当前进程环境中，完成预检后会清理；不会读取或改写 `config.json`。

如果本机 PowerShell 的执行策略禁止脚本，可只对当前窗口临时放行（关闭窗口后恢复），不要修改 LocalMachine 或 CurrentUser 策略：

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force
.\private-preflight.ps1 -Config .\config.example.json
```

也可以不改变当前窗口策略，直接启动一次性旁路进程：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\private-preflight.ps1 -Config .\config.example.json
```

如果不希望运行 PowerShell 脚本，也可以使用 Python 入口（从任意目录调用均可）：

```powershell
python C:\Users\baby\Desktop\LimeFinance\codex-binance\private_preflight.py --config config.example.json
```

它会隐藏输入 secret，并在进程结束时清理环境变量。

主网常驻启动必须使用单独的本地配置（从 `config.example.json` 复制，保持密钥字段为空），并明确确认：

```powershell
Copy-Item .\config.example.json .\config.live.local.json
# 在 config.live.local.json 中将 dryRun 改为 false、allowLiveTrading 改为 true
# 实盘配置的 stateFile/logDir/dataDir 应与 dry-run/testnet 使用独立目录
.\run-live.ps1 -Config .\config.live.local.json -ConfirmLive
```

`run-live.ps1` 会再次交互式读取密钥；`-ConfirmLive`、两个配置开关和环境变量确认缺一不可。首次运行建议先加 `-Preflight`，它只执行 GET 检查。

不使用 PowerShell 时，可用等价的 Python 入口：

```powershell
python C:\Users\baby\Desktop\LimeFinance\codex-binance\run_live.py `
  --config config.live.local.json --confirm-live --preflight
```

预检成功后，去掉 `--preflight` 才会启动常驻实盘循环；`--once` 只运行一轮，但仍可能真实下单。

若要让异常退出自动拉起，可在确认当前没有其它主网实例后使用监督入口：

```powershell
python C:\Users\baby\Desktop\LimeFinance\codex-binance\supervise_live.py `
  --config config.live.local.json --confirm-live
```

监督入口只在进程环境中传递密钥，子进程使用 `--non-interactive`，不会把密钥写进命令行；它检查 `runner.lock` 防止重复启动，并在子进程异常退出或心跳长时间失效时按退避策略重启。任务计划程序等非交互场景必须预先以安全方式设置 `BINANCE_API_KEY`、`BINANCE_API_SECRET`，再加 `--non-interactive`；不要把密钥直接写入任务命令或日志。

如果不希望把密钥放进持久化环境变量，可先在当前 Windows 用户下创建 DPAPI 加密文件，再让监督器接管已有实例：

```powershell
python .\credential_store.py --import-config .\config.json --output .\state\live-credentials.dpapi
python .\supervise_live.py --config .\config.live.local.json `
  --credential-file .\state\live-credentials.dpapi --adopt-existing --confirm-live --non-interactive
```

DPAPI 文件只能由创建它的 Windows 用户解密；它已被 `.gitignore` 排除。监督器会等待现有 PID 退出后再接管，不会在旁边启动第二个交易循环。

启动长期循环前可先做只读预检：

```powershell
python -m binance_bot --config .\config.json --preflight
```

预检即使配置 `dryRun: false` 也只进行 GET 请求，不需要设置实盘变更确认变量；真正的 `--once` 或常驻执行仍需要三重实盘闸门。

数据、循环审计和本地状态分别写入配置中的 `dataDir`、`logDir`、`stateFile`；示例 dry-run/testnet 已使用独立目录，避免覆盖主网状态。所有输出都会经过敏感字段脱敏。

常驻进程可由 Windows 任务计划程序或外部守护进程托管；[healthcheck.ps1](C:/Users/baby/Desktop/LimeFinance/codex-binance/healthcheck.ps1) 会检查心跳是否新鲜、是否处于安全模式，适合作为重启/告警探针。代码本身不会擅自注册系统任务或启动实盘进程。

基线策略也可以离线回测，不读取密钥、不访问网络：

```powershell
python -c "from binance_bot.backtest import run_backtest; print(run_backtest([]).to_dict())"
```

## 下一阶段

在实盘能力之前，仍必须完成测试网/模拟环境的长时间验证、手续费/滑点回测、人工审批、告警值守和密钥轮换；未公开接口则需要先补充可验证的接口报告。
