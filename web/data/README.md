# 指标数据 / TradingData

这是一个交易人工看盘大屏，默认面向 4K（3840 × 2160）显示器。静态前端配合 Cloudflare Pages / D1 保存个人账号配置与指标，不接入交易账户、不下单。

“Pine 自定义指标”实验性模式支持直接粘贴 v5/v6 源码，运行到单币六图或 Top20↑↓ 涨跌榜，并保存到自己的账号。兼容范围、隔离机制、行情缓存及测试方法见 [Pine 说明](pine/README.md)，许可证及对应源码见 [许可证](pine/LICENSES.md)。这不是 TradingView 官方 Pine 引擎，不保证完整兼容。

作为 LimeFinance 官网的子页面，访问地址为 `https://limefinance.org/data`。官网桌面和手机导航在“Web3 生态”后提供“指标数据 / TradingData”入口；页面名称沿用官网的 `lime-lang` 语言偏好，点击看盘页左上角 Logo 可返回官网。官网顶部和手机菜单不再显示“联系 LimeFinance”按钮。

## 已实现

- 从币安 USDⓈ-M Futures 的 `exchangeInfo` 白名单读取可交易的 USDT 本位加密货币永续合约，并按滚动 24 小时涨跌幅生成涨幅前 20 / 跌幅前 20；不会混入现货、交割合约或其他交易所。
- 榜单默认每 30 秒刷新一次；刷新失败会保留上一份快照并显示错误状态。
- 总览图表按当前选中的榜单优先、每批 4 个 Widget 分批初始化，降低 40 个 Widget 同时初始化造成的卡顿。
- TradingView 图表默认传入每个合约从币安 `onboardDate` 到当前时间的完整范围对象，保留用户选择的 `1m / 5m / 15m / 1h / 1d` 周期，首次打开时尽可能显示全部可用历史 K 线并缩到完整范围；用户仍可在图表内继续手动缩放。不能使用字符串 `ALL` 预设，因为 Widget 会同时把周期改成更大的聚合周期。
- 顶部使用一个圆角胶囊切换按钮，固定显示 `Top20↑↓`，当前榜单的箭头点亮，点击即可切换；4K 下单榜采用 5 列 × 4 行。两榜的图表保留在页面中，切换不重新创建。
- 看盘控制栏默认嵌入官网顶部导航，与 Logo 和官网导航同一行；拖动控制栏空白区域时会脱离导航并变为固定悬浮栏，仍可自由移动，不占用 K 线布局；中等宽度会收起状态文字，避免顶部横向溢出。
- 总览固定显示每榜前 20 币，支持顶部批量周期切换，以及每张卡片独立快速切换 `1m / 5m / 15m / 1h / 1d`；锁图标可暂停榜单倒计时和刷新，解锁后恢复。
- 定时刷新只更新外层数字和 CSS 排列，不把保留的图表节点移出页面。新币进入榜单时单独加载；页面标签切换保留已经打开的视图。
- TradingView Advanced Chart Widget 只显示 Binance 永续合约图表；榜单、下拉选择和自选格都会经过同一份币安合约白名单校验，特殊中文代码使用显式 TradingView 映射。
- 单币固定六图多周期视图（1m / 5m / 15m / 1h / 4h / 1D），顶部支持搜索币安合约，支持均线或 RSI + MACD 作为 Widget 的默认内置指标。
- 自选对比视图支持最多 8 个观察格，币种、周期和布局偏好保存在浏览器本地。

## 图表重载修复与验证

原来刷新榜单会先把旧卡片移入 `DocumentFragment`，再用 `replaceChildren` 插回。即使 DOM 节点和 `tvKey` 一样，iframe 的浏览上下文仍会被销毁，导致每 30 秒整批重载。现在只修改保留卡片的文字和 CSS `order`，仅删除退出的卡片、添加新的卡片。

单币固定六图复用相同周期的图表；自选格拥有独立标识，删除、编辑某一格不会重载其他格，重复币种 / 周期也分别保留。主动改变某张图的合约、周期或默认指标仍需重新初始化该 Widget。

回归测试位于 `tests/iframe-lifecycle.test.cjs`，使用模拟行情和本地真实 iframe 文档，检查文档实例而不只数 DOM 节点。覆盖连续定时刷新、排名交换、新币进入、锁定 / 解锁、接口失败、顶部榜单切换、固定六图、合约搜索下拉、单卡编辑以及重复自选。测试数据只在隔离测试页面中使用。

在已安装 Playwright 及 Chromium 的 Node.js 环境运行：

```powershell
node --test tests/iframe-lifecycle.test.cjs
```

可通过 `CHROME_PATH` 指定本机 Chrome / Brave 可执行文件。`tests/live-widget-check.cjs` 是单独运行的真实网络检查，使用币安与 TradingView，观察自动刷新并将 4K 截图保存到系统临时目录；它不属于离线回归测试。

旧版本在一次不变快照刷新后，iframe 文档请求由 40 次增加到 80 次，修复后保留的实例不重载。真实网络检查可观察多轮刷新及榜单切换不重建保留图表。Widget 内部是否已完成行情加载需另行核对，不能将“iframe 已创建”当成“全部 K 线正常”。

## 本地运行

从官网 `web` 根目录启动静态服务器，以同时提供首页和 `/data` 子页面：

```powershell
cd C:\Users\baby\Desktop\LimeFinance\web
python -m http.server 8080
```

然后打开 <http://localhost:8080>，通过官网导航进入，或直接打开 <http://localhost:8080/data>。

页面运行需要浏览器能够访问：

- `https://fapi.binance.com`：只用于读取合约信息和 24 小时 ticker 榜单；
- `https://s3.tradingview.com`：用于加载 TradingView Widget；
- TradingView 相关行情连接：由 Widget 自己管理。

## 随官网发布

将整个 `web` 目录作为官网静态站点发布，保留其下的 `data` 文件夹。首页继续使用 `/`，看盘页使用 `/data`；无需独立项目或子域名。若使用 Vercel 托管整个官网，设置为：

1. **Root Directory**：`web`（如果仓库根目录就是官网文件，则使用仓库根目录）
2. **Framework Preset**：`Other`
3. **Build Command**：留空
4. **Output Directory**：`.`（或留空，取决于 Vercel 面板版本）
5. **Install Command**：留空

页面以 `/data/` 为资源基准地址，兼容静态托管直接返回 `/data`，也兼容跳转到 `/data/` 的服务器。不要将根目录统一回退到首页覆盖 `/data` 目录。

## 数据和看盘边界

榜单使用币安 REST 的全量 24h ticker 快照；图表 K 线与 Widget 内置指标来自 TradingView。TradingView Widget 不提供把币安自算指标或自有 K 线注入图表的接口，因此本版没有实现 Pine Script、自定义指标或交易下单。

页面用于人工观察，涨跌榜不等于交易信号。正式看盘前应核对 TradingView 的交易所、合约类型和实时状态，并自行确认延迟、网络和浏览器资源占用。
