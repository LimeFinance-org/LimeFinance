import { Connection } from "@solana/web3.js";
import { loadConfig } from "./config.mjs";
import { formatUsd } from "./format.mjs";
import { resolveWallet } from "./keypair.mjs";
import {
  enrichWithJupiterPrices,
  enrichWithJupiterTokenInfo,
  enrichWithHistory,
  enrichWithBinancePrices,
  enrichWithPumpFunPrices,
  scanWallet,
} from "./portfolio.mjs";

function parseArgs(argv) {
  const options = {
    json: false,
    noPrices: false,
    noHistory: false,
    includeZero: false,
  };
  for (let index = 0; index < argv.length; index += 1) {
    const argument = argv[index];
    if (argument === "--json") {
      options.json = true;
    } else if (argument === "--no-prices") {
      options.noPrices = true;
    } else if (argument === "--no-history") {
      options.noHistory = true;
    } else if (argument === "--include-zero") {
      options.includeZero = true;
    } else if (argument === "--config") {
      options.configPath = argv[++index];
      if (!options.configPath) throw new Error("--config 后需要配置文件路径");
    } else if (argument === "--help" || argument === "-h") {
      options.help = true;
    } else {
      throw new Error(`未知参数：${argument}`);
    }
  }
  return options;
}

function printHelp() {
  console.log(`用法：
  npm run scan
  npm run scan -- --json
  npm run scan -- --no-prices
  npm run scan -- --no-history
  npm run scan -- --include-zero
  npm run scan -- --config C:/path/to/config.json

说明：
  这是只读仓位检测，不会签名、发送或广播交易。
  私钥只用于本地校验地址，不会打印到终端。
`);
}

function printReport(report) {
  console.log("LimeFinance SOL 仓位检测");
  console.log(`钱包：${report.walletAddress}`);
  console.log(`网络：${report.network}`);
  console.log(`承诺级别：${report.commitment}`);
  console.log(`扫描 slot：${report.slot}`);
  console.log("");
  console.log(`SOL：${report.nativeSol.amount}`);
  if (report.nativeSol.usdValue !== undefined) {
    console.log(
      `     价格 ${formatUsd(report.nativeSol.usdPrice)}，估值 ${formatUsd(report.nativeSol.usdValue)}`,
    );
  }
  console.log(`Token 账户：${report.tokenAccountCount}`);
  console.log("");

  if (report.tokens.length === 0) {
    console.log("没有发现非零 SPL Token 仓位。");
  } else {
    console.log("SPL Token 仓位：");
    for (const token of report.tokens) {
      const value = token.usdValue === undefined ? "价格不可用" : formatUsd(token.usdValue);
      const label = token.symbol
        ? `${token.symbol}${token.name ? ` (${token.name})` : ""}`
        : token.mint;
      console.log(
      `- ${label}  数量=${token.amount}  价格=${token.usdPrice === undefined ? "不可用" : formatUsd(token.usdPrice)}  估值=${value}  来源=${token.priceSource || "Jupiter"}`,
      );
      const comparison = [
        ["币安 Web3", token.binanceUsdPrice],
        ["Pump.fun", token.pumpfunUsdPrice],
        ["Jupiter", token.jupiterUsdPrice],
      ]
        .filter(([, price]) => price !== undefined)
        .map(([source, price]) => `${source}=${formatUsd(price)}`)
        .join("，");
      if (comparison) console.log(`  价格对照：${comparison}`);
      console.log(
        `  mint=${token.mint}  decimals=${token.decimals}  账户=${token.tokenAccounts.length}`,
      );
      if (token.history?.firstReceived) {
        const first = token.history.firstReceived;
        const wording =
          first.kind === "swap_or_trade_evidence" ? "疑似买入/交易" : "首次收到";
        console.log(
          `  ${wording}=${first.timeShanghai}  delta=${first.delta}  tx=${first.signature}`,
        );
      }
      if (token.history?.truncated) {
        console.log("  历史：达到扫描上限，首次时间可能还可向前追溯");
      }
    }
  }

  if (report.totalUsdValue !== undefined) {
    console.log("");
    console.log(
      `已获取 ${report.pricedHoldingCount} 个资产的价格，总估值约 ${formatUsd(report.totalUsdValue)}。`,
    );
  }
  for (const warning of report.warnings) {
    console.warn(`警告：${warning}`);
  }
}

async function main() {
  const command = process.argv[2] || "scan";
  const options = parseArgs(process.argv.slice(command === "scan" ? 3 : 2));
  if (options.help) {
    printHelp();
    return;
  }
  if (command !== "scan") {
    throw new Error(`暂不支持命令：${command}`);
  }

  const config = await loadConfig(options.configPath);
  const { publicKey } = await resolveWallet(config);
  const connection = new Connection(config.rpcUrl, config.commitment);
  let report = await scanWallet({
    connection,
    publicKey,
    commitment: config.commitment,
    includeZeroBalances: config.includeZeroBalances || options.includeZero,
    network: config.network,
  });

  if (config.includePrices && !options.noPrices && config.network === "mainnet-beta") {
    report = await enrichWithJupiterPrices(report, config.jupiterApiKey);
    report = await enrichWithJupiterTokenInfo(report, config.jupiterApiKey);
    report = await enrichWithPumpFunPrices(report, config.priceSource === "pumpfun");
    report = await enrichWithBinancePrices(report, config.priceSource === "binance");
  }

  if (config.includeHistory && !options.noHistory) {
    report = await enrichWithHistory(report, {
      connection,
      commitment: config.commitment,
      limit: config.historyLimit,
      eventsLimit: config.historyEventsLimit,
    });
  }

  if (options.json) {
    console.log(JSON.stringify(report, null, 2));
  } else {
    printReport(report);
  }
}

main().catch((error) => {
  console.error(`扫描失败：${error instanceof Error ? error.message : "未知错误"}`);
  process.exitCode = 1;
});
