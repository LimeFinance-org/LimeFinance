# 账号与个人配置

实现了 `/data/` 的账号注册、登录、退出和个人配置同步。已经创建 `limefinance-accounts`（正式）和 `limefinance-accounts-preview`（预览）两个独立 D1，配置见 `wrangler.jsonc`。预览站点的真实注册、登录、配置保存与恢复、退出测试通过。

## Cloudflare Pages 接入

1. 在现有官网的 Cloudflare Pages 项目创建/绑定 D1，绑定名必须为 `DB`。不要创建新的官网项目或改动域名。
2. 对该数据库执行 `migrations/0001_accounts.sql`，创建账号、会话、个人配置和限流表。迁移为新增表，不删除已有数据。
3. 设置兼容性标志 `nodejs_compat`，兼容日期 `2026-09-10`。本地使用 Miniflare 4 / workerd 的 `2026-08-06` 日期验证；上线时仍需生产冒烟验证。
4. Pages 发布根目录为本站文件根目录。`_worker.js` 为 Advanced mode 入口，会打包 `server/account.mjs`；`_routes.json` 只将账号 API 与受保护的源码路径交给 Worker，其他页面继续静态托管。若实际部署为 Workers Static Assets 而非 Pages，需要先确认现有配置，再配置入口与 `ASSETS`、`DB` 绑定，不能直接套用 Pages 配置。
5. 在预览环境先验证注册、登录、跨设备恢复、退出和两个账号隔离，再发布生产环境。必须使用 HTTPS。
6. 密码哈希为 Node crypto scrypt，N=16384、r=8、p=5、随机盐，使用 OWASP 列出的参数组合。Cloudflare 线上 PBKDF2 最多支持 100,000 次，不能满足原计划 600,000 次，因此未采用该方案。需验证账号请求的实际 CPU 消耗是否符合套餐限制，必要时选择适合的后端/套餐，由站点管理员确认费用。

## 行为与安全边界

- 账号为不区分大小写的 3–32 位 ASCII 字母、数字、下划线；密码为 15–128 个 JS 字符，不静默截断，不保存明文。
- 不绑定邮箱，因此没有自助密码找回；注册界面已提示。
- 会话 7 天有效，Cookie 为 `__Host-` / HttpOnly / Secure / SameSite=Strict。数据库只存 token 的 SHA-256 摘要。退出注销该账号所有设备的会话。
- 写操作校验同源 Origin，D1 参数绑定避免 SQL 注入。用户身份只从服务器会话取得，客户端不能指定其他用户。
- 注册/登录限 IP 和账号频率；配置保存限账号频率。上线仍应设置 Cloudflare WAF/机器人防护以防分布式滥用与额度耗尽。
- 配置使用 revision 乐观锁，冲突不覆盖。用户可以重新载入云端配置，本机旧副本保留在账号专用的 `:backup` 存储键。
- 登录用户使用独立 localStorage 键；游客配置不会自动导入账号。云端登录失败不会开启同步。共享电脑上同源脚本仍可读取本地存储，本机缓存不是加密保险箱。
- 目前同步自选、周期、默认指标等已有配置；并没有实现 Pine 代码执行，也没有把 TradingView 图表改为自有行情引擎。
- 暂无密码修改、账号删除和管理员恢复界面，需要后续实现；不要将本版描述成完整身份平台。

## 本地测试

测试依赖安装在站点外，避免将依赖目录或临时数据库发布到官网。

```powershell
npm install --prefix "$env:TEMP/lime-auth-tools" miniflare@4 playwright
node --test web/data/tests/account.test.cjs
node --test web/data/tests/account-browser.test.cjs
```

可使用 `LIME_AUTH_TOOLS` 指定测试依赖目录，`CHROME_PATH` 指定浏览器路径。
测试用临时 D1，不会向生产站点创建测试账号。

2026-09-10 验证：账号后端和浏览器共 9 项测试通过，桌面 1440px、手机 390px 弹窗已检查。云端预览端到端测试通过。旧 `iframe-lifecycle.test.cjs` 的 7 项图表回归未全部通过；其中重载计数及榜单恢复两项已在修改前发布副本复现相同失败，导航测试仍查找已删除的旧元素。此轮未修改图表生命周期实现，不能将账号测试结果视为全部图表回归通过。
