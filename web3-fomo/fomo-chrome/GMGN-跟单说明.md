# GMGN 跟单（0.3.0）

- 0.2.9 修正 `/v1/user/info` 原生余额行解析：仅使用可解析的余额字段，优先人类可读 `balance`，忽略格式化美元字段和无关的零值字段；同时兼容原始最小单位字段，避免 SOL 显示为0及 EVM 原生余额报“金额格式无效”。

现有 Chrome 侧栏扩展的新增功能，不是 Rust 项目。开发目录仍为当前 `fomo-chrome`，刷新已加载的扩展即可；**不要卸载**，以保留原有 FOMO / Telegram 配置。

## 已接入的代码

- 跟单页：Gmgn / Fomo，默认 Gmgn；Fomo 保留占位。
- API Key 关联的钱包列表、现金余额、链图标与 USDT 近似估值；余额每60秒更新，买入前再次读取。
- 比例算法：`对方这笔买入的美元金额 ÷ 对方账户总资产 × 我的全链可用现金合计`。
- 例如：`1000 ÷ 10000 × 1000 = 100`。全链基数涵盖当前 API Key 绑定的所有已支持钱包，不是仅目标链、也不是仅所选执行钱包。
- 固定金额模式；单笔上限、北京时间每日预算、滑点、信号有效期、每钱包 Gas 预留。
- 不需要手动选择执行钱包或支付资产：目标链自动选择有足够余额并保留 Gas 的钱包，支付资产优先使用原生币，其次 USDC、USDT；同一信号只选择一个钱包下单。
- 仅新 FOMO BUY；不跟卖出、站外、转入、转出、历史或方向未知信号。
- Telegram 推送设置支持仅显示链图标的多选筛选，默认全选；取消某条链只停止该链的 Telegram 推送，不改变信号记录或 GMGN 跟单。
- 优先现金不足时，可尝试直接用同链其他充足的现金资产换入目标币；不拆分、不卖已有代币持仓。
- 下单前检查报价的链上地址、输入数量、滑点和最小输出；先保存防重复台账，再提交 POST。
- 查询订单明确确认成交才播放 `assets/trade-success.mp3`，与用户提供的 `audio_1.mp3` 内容一致。声音需侧栏打开且浏览器允许播放；提供“试听”按钮。
- 状态不明确不自动重发；停止监控、关闭侧栏或重启均不会自动启用真实跟单。已提交的订单不会因停止而撤回。

## 尚未完成：跨链调资

用户要求的完整流程是：目标链资金不足 → 使用其他链的 USDC / USDT / 原生币 → 跨链兑换到账 → 在目标链买入。

已核对 GMGN 官方 Wiki、交易文档及 OpenApiClient：公开的 `/v1/trade/swap` 和 `/v1/trade/multi_swap` 只有单个 `chain`，并非跨链接口。未确认跨链报价、源链交易授权、桥订单、到账查询接口。因此目前记录“待调资（未下单）”，**不会自动桥接、转账或恢复这条旧信号**。需要额外的跨链服务及费用/超时规则后再实现，不应把“多链支持”当成“支持跨链转钱”。

## 设置

1. 刷新扩展，打开侧栏 → 跟单 → Gmgn → 右上角设置。
2. 填入 GMGN Agent API Key。它本机保存；留空保留原值。
3. 真实下单/订单查询还需 **GMGN API 签名私钥**，不是钱包私钥/助记词。支持 PKCS#8 `BEGIN PRIVATE KEY`，RSA-PSS/SHA256 或 Ed25519，须与 API Key 绑定的公钥一致。通过文本或 PEM 文件导入。
4. 私钥仅在 `chrome.storage.session`，Chrome 本次会话内可供后台服务恢复；重启浏览器需再次导入。API Key/规则/订单在 `chrome.storage.local`。两种存储均限制为受信任扩展上下文，不在项目文件里落密钥，不在日志/界面快照中回传密钥。
5. 刷新余额，保存跟单规则。系统会从 API Key 返回的钱包中自动选择目标链和可用支付资产。启动 FOMO 监控后，再手动“启用真实跟单”。这会产生真实、不可逆的花费。
6. GMGN 拒绝请求时检查 API Key、公钥绑定、IP 白名单、机器时钟及其 IPv4 限制；不要更换成 FOMO 登录 Token。

## 资金口径与当前验证边界

- 可用现金仅统计 GMGN 返回且经过地址核验的原生币/USDC/USDT，按 GMGN 美元报价估值，扣除每钱包 Gas 预留；不将其他代币持仓市值当作可用现金。
- 当前链：Robinhood、BSC、SOL、Base、ETH。BSC/SOL/ETH 配置 USDT；Base 未凭符号推断桥接 USDT。Robinhood 使用已核对的 USDG 现金合约（地址仍是项目已有抓包确认的地址）；BSC 原生余额查询零地址，价格元数据使用 WBNB 合约，避免 GMGN 对 BSC 零地址返回 ETH 时误估值。仍需 GMGN 返回地址、符号和精度一致的信息才能计入。
- 链名匹配忽略大小写、首尾空格，并仅转换已知别名（如 Solana → sol、Ethereum → eth、BNB → bsc）。未知链不会根据 `0x` 地址猜成 BSC/ETH，也不会擅自配置原生币或稳定币地址。
- 0.2.2 对未接入链保留独立明细，不请求该链余额，继续读取已接入链。日志的“GMGN 钱包链”列出实际返回链名和条数；不记录完整钱包响应或凭证。部分成功时显示“已读取可用小计（非全链）”及完整钱包数，而非虚假的全链合计。任意钱包不完整时仍停止真实跟单，包括固定金额模式；需要处理完错误后手动启用。
- USDT 显示是按 USD 的近似单位，不是声称每个稳定币恒等于1美元；支付数量按支付代币实际美元报价换算。
- 未知链、未知单位、不完整价格、过期快照不当成0；全链比例资金不完整时暂停，避免少算/放大分母。
- `wallet_token_balance` 当前返回 `{"balances":[{"wallet_address":"…","token_address":"…","balance":"人类可读数量","decimal":0,…}]}`。其中 `decimal` 不是代币精度（实测响应为0），插件使用同一代币 `token/info` 已确认的 `decimals` 转换 `balance`；原生币则使用链固定精度（SOL=9、EVM 原生币=18），包括 `token/info` 返回的嵌套 `token.decimals`，避免 `0.00198 SOL` 被截断成0；同时校验返回的钱包和代币地址。Robinhood 现金按 USDG 的接口符号核验；BSC 原生余额的数量查询仍使用零地址，报价单独取 WBNB。也兼容带单位的 `raw_balance` / `human_balance` 旧格式，缺少余额或数组不唯一会报错，不会猜单位后下单。**尚未完成用户个人钱包实时响应核对及真实交易验证。**
- 已用官方公开演示 Key 只读请求 BSC USDC、原生资产及 SOL USDC，确认报价位于 `price.price`、余额位于 `balances[].balance`；0.2.2 同时兼容嵌套/旧版标量报价和当前余额数组，并校验嵌套报价地址、钱包地址。该演示 Key 返回空钱包列表，不能用来断言用户实际返回了哪种未知链。
- 报价失败、余额不足、Gas不足或超过上限均跳过；不会把全链资金当成已经位于目标链的钱。
- 保留最多5000笔防重复台账，满后停止新交易，不自动删除。GUI 显示最近100笔；原运行日志仍最多5000条并可导出。
- 当前没有自动卖出、止盈止损或跨链交易。

## 接口

基址 `https://openapi.gmgn.ai`，`X-APIKEY`，每次生成新的 Unix 秒 `timestamp` 和 UUID `client_id`。仅签名接口额外带 `X-Signature`。

| 操作 | 方法与路径 | 认证 |
| --- | --- | --- |
| 关联钱包 | GET `/v1/user/info` | API Key |
| 单币现金余额 | GET `/v1/user/wallet_token_balance` | API Key |
| 价格和精度 | GET `/v1/token/info` | API Key |
| 下单报价 | GET `/v1/trade/quote` | API Key |
| 提交买入 | POST `/v1/trade/swap` | API Key + API 私钥签名 |
| 核对成交 | GET `/v1/trade/query_order` | API Key + API 私钥签名 |

签名原文：`路径:按key排序并编码的query:精确JSON请求体:timestamp`。请求体与签名使用相同序列化字符串。POST 不自动重试，429 按服务端重置时间冷却。

## 本地验证

```powershell
cd C:\Users\baby\Desktop\LimeFinance\web3-fomo\fomo-chrome
node --test tests/*.test.mjs
node tests/preview.mjs
```

未知链/部分余额界面可用 `node tests/preview.mjs --unknown-chain` 预览（先停止普通预览服务，端口相同）。预览中的 `newchain` 只是模拟链名，不表示已查询用户钱包；`arc`、`stable` 按需求在真实刷新中忽略。

预览地址 `http://127.0.0.1:19245/panel.html`。只有模拟数据，不接收真实认证，不发送真实 GMGN / FOMO / Telegram 请求。

来源：

- [用户提供的 GMGN 中文 Wiki](https://github.com/GMGNAI/gmgn-skills/wiki/Home-Chinese)
- [GMGN OpenApiClient](https://github.com/GMGNAI/gmgn-skills/blob/main/src/client/OpenApiClient.ts)、[官方签名实现](https://github.com/GMGNAI/gmgn-skills/blob/main/src/client/signer.ts)
- [交易参数与状态](https://github.com/GMGNAI/gmgn-skills/blob/main/skills/gmgn-swap/SKILL.md)、[钱包文档](https://github.com/GMGNAI/gmgn-skills/blob/main/skills/gmgn-portfolio/SKILL.md)
- [官方组织示例：钱包列表/Robinhood原生币](https://github.com/GMGNAI/skillmarket-demos/blob/main/aitrader/app.py)
- [Tether 官方 SOL/ETH USDT 地址](https://tether.to/en/supported-protocols/)、[Binance 官方现金地址表](https://www.binance.com/en-JP/skills/detail/binance-web3/binance-agentic-wallet)
