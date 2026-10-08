# Pine 自定义指标（实验性）

入口：`/data/` → 单币多周期，编辑器位于图表下方。
直接粘贴源码，点击“应用到所有图表”。修改源码中的
`input` 默认参数后重新运行。编辑器可折叠以增加图表可见空间。

点击“应用到所有图表”会将当前叠加列表同时应用到六图、Top20 榜单和自选图表。
切换 ↑ / ↓ 时复用已创建图表；只计算当前可见榜单，每次最多一个隔离脚本运行。
排行更新只调整保留币种的顺序，新增币种才创建图表，退出榜单的图表会释放。
顶部总览周期同样作用于 Pine 榜单。榜单卡片提供 `1m / 3m / 5m / 15m / 1d` 快速切换，
指标编辑和清空叠加统一在“单币多周期”中进行。默认使用原生 Lightweight Charts，
不加载 TradingView 嵌入图表。
编辑中的草稿不会自动覆盖已经应用的指标。

登录后，“保存指标”把源码保存到该账号的 Cloudflare D1 指标库；其他账号
不可读取或删除。未登录时只保存到本浏览器，不自动上传访客指标。每人最多
20 个指标，每份源码最多 64KB。跨设备同时修改时使用 revision 检测冲突。
脚本不写入 Git 仓库，不发送给 TradingView，不在服务器执行。

基础指标和 Pine 支持最多 5 项混合叠加，允许同类指标使用不同参数。
基础指标支持 EMA、SMA、BOLL、RSI、MACD、ATR、成交量，可配置周期和线条颜色。
添加或修改后的叠加列表、参数、颜色、源码，以及六图和 Top20 各自应用的组合，
随账号配置自动同步。更换浏览器登录同一账号后自动恢复；以“配置已同步到云端”为准。
云端只保存配置和源码，不保存指标计算结果；行情目前仍为浏览器请求和本机缓存。
整套配置受 1MB 大小限制，未登录时仅保存到本浏览器。

## 兼容范围

- PineTS 0.9.33 解析 Pine v5/v6；常见 Pine v4 `study` 指标会自动转换为兼容写法；不是 TradingView 官方 Pine 引擎，不保证完全一致。
- 普通 `indicator`、旧式 `study`、`input` 默认值、常见 `ta` 运算、`plot` 曲线/柱状图和副图。
- 不支持 `strategy` 回测、`request.*` 多周期/多品种请求、外部 Pine 库。
- `plotshape`、表格、标签、线段、填色等尚未完整渲染，会提示未显示的绘图类型。
- Pine 自定义脚本参数通过源码修改；基础指标提供参数和颜色表单。不提供策略交易或 TradingView 私密指标读取。
- 单份脚本超时 10 秒会被终止；每份最多 16 条输出、叠加最多 80 条，每图最多 5000 根 K 线。

## 行情与显示

浏览器从币安 USDT 永续公共 K 线 API 获取数据，无需币安账号或 API 密钥。
初次每图 1000 根，向历史方向拖动到左侧边界后自动逐批增加，最高 5000 根；不宣称无限全历史。
首次加载会将最新 K 线放在绘图区约 80% 的位置，之后保留用户拖动的位置。
活动页每 15 秒更新（不是逐笔行情）；隐藏页面不发起定时计算。
行情缓存位于本机 IndexedDB，最多 40 组币种/周期数据，失败回退明确标为过期缓存。
币安访问受到地区或网络限制时显示错误，不伪造价格，也不绕过访问限制。

## 安全边界

Pine 引擎运行在 `sandbox="allow-scripts"` 的不透明来源 iframe 内的独立 Worker，
没有 `allow-same-origin`。CSP `connect-src 'none'` 禁止计算器联网，
无法读取站点 Cookie、页面 DOM 或 IndexedDB。父页面只传递行情和源码，
输出作为数字绘图，不作为 HTML 插入。取消或超时会销毁 Worker/iframe。
源码来自用户，仍可能消耗浏览器 CPU/内存；浏览器 Worker 不是严格内存配额容器。

## 部署和测试

现有站点无需构建器，`pine/`（含 vendor 和许可证）必须完整发布。
先在预览和生产 D1 执行 `migrations/0002_indicators.sql`，再发布新服务端和前端。
数据库绑定沿用 `wrangler.jsonc`，详见根目录 `ACCOUNT-DEPLOYMENT.md`。
依赖、对应源代码和许可证见 [LICENSES.md](LICENSES.md)。

测试使用 Node 24、Playwright、Chrome 和 Miniflare：

```powershell
# 在独立测试目录安装，不将 node_modules 发布到站点
npm install --prefix "$env:TEMP/lime-auth-tools" playwright miniflare@4
node --test data/tests/account.test.cjs data/tests/account-browser.test.cjs data/tests/pine-browser.test.cjs
```

可设置 `LIME_AUTH_TOOLS`、`CHROME_PATH`。可选 `LIME_PINE_TEST_SOURCE` 指向本地
私有指标做粘贴测试，该源码不会复制到仓库。浏览器测试使用确定性模拟行情，
检查六图绘制、Top20 涨跌榜应用与缓存切换、周期更新、SMA 数值、80% 锚点、历史加载、错误恢复、隔离和跨设备保存；
不等于已将全部 Pine 函数与 TradingView 逐点校验。
