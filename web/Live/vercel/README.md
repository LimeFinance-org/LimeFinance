# live.limefinance.org

币安合约持仓与历史展示网站，运行于 Node.js 24 / Vercel。

## 本地验证

```sh
npm ci
npm test
```

## 自动部署

此仓库根目录就是 Vercel 项目根目录。`main` 为生产分支，推送后由 Vercel 的 GitHub 集成自动构建并更新 https://live.limefinance.org 。函数区域为东京 `hnd1`。

本地源代码位于 `C:/Users/baby/Desktop/LimeFinance/web2/vercel`：

```sh
git add <本次修改的文件>
git commit -m "Describe the change"
git push origin main
```

账户、Redis、加密和管理认证配置继续保存在现有 Vercel 项目的环境变量中。不要提交 `.env`、`.vercel` 或部署令牌。

历史持仓计算方式与限制见 [HISTORY_FIX.md](HISTORY_FIX.md)。
