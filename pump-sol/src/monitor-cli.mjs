import { runPumpFunMonitor } from "./monitor.mjs";

function parseArgs(argv) {
  const options = {
    live: false,
    confirm: false,
    once: false,
  };
  for (let index = 0; index < argv.length; index += 1) {
    const argument = argv[index];
    if (argument === "--live") options.live = true;
    else if (argument === "--confirm-auto-sell") options.confirm = true;
    else if (argument === "--once") options.once = true;
    else if (argument === "--config") {
      options.configPath = argv[++index];
      if (!options.configPath) throw new Error("--config 后需要配置文件路径");
    } else if (argument === "--help" || argument === "-h") options.help = true;
    else throw new Error(`未知参数：${argument}`);
  }
  return options;
}

function printHelp() {
  console.log(`用法：
  npm run monitor -- --once
  npm run monitor
  npm run monitor -- --live --confirm-auto-sell

默认是 dry-run：启动后固定每 1000ms 检测一次新持仓；发现第一个新币后，固定每 1200ms 监控该币价格，达到阈值时只生成未签名交易，不会签名、发送或广播。
只有明确同时提供 --live 和 --confirm-auto-sell 才会启用实盘自动卖出。
--once 只运行一轮，适合先做只读验证。
`);
}

async function main() {
  const options = parseArgs(process.argv.slice(2));
  if (options.help) return printHelp();
  await runPumpFunMonitor(options);
}

main().catch((error) => {
  console.error(`监控失败：${error instanceof Error ? error.message : "未知错误"}`);
  process.exitCode = 1;
});
