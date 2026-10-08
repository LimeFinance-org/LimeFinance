import { Connection } from "@solana/web3.js";
import { loadConfig } from "./config.mjs";
import { resolveWallet } from "./keypair.mjs";
import { scanWallet } from "./portfolio.mjs";
import {
  SOL_MINT,
  buildUnsignedJupiterSwap,
  getJupiterQuote,
  inspectUnsignedTransaction,
  signAndSendJupiterSwap,
} from "./trading.mjs";

const DEFAULT_OUTPUT_MINT =
  "G8zCTV5eExTph9FXEGnSx829D2LE7q4Yhaggu7PWpump";

function parseArgs(argv) {
  const options = {
    inputMint: SOL_MINT,
    outputMint: DEFAULT_OUTPUT_MINT,
    amountRaw: "1000000",
    slippageBps: null,
    maxPriorityFeeLamports: null,
    json: false,
    slippageBpsProvided: false,
    inputMintProvided: false,
  };
  for (let index = 0; index < argv.length; index += 1) {
    const argument = argv[index];
    const next = () => {
      const value = argv[++index];
      if (value === undefined) throw new Error(`${argument} 后需要参数`);
      return value;
    };
    if (argument === "--input-mint") {
      options.inputMint = next();
      options.inputMintProvided = true;
    }
    else if (argument === "--output-mint") options.outputMint = next();
    else if (argument === "--amount-raw") options.amountRaw = next();
    else if (argument === "--slippage-bps") {
      options.slippageBps = Number(next());
      options.slippageBpsProvided = true;
    }
    else if (argument === "--max-priority-fee-lamports") {
      options.maxPriorityFeeLamports = Number(next());
    } else if (argument === "--user-public-key") options.userPublicKey = next();
    else if (argument === "--confirm-sell-all") options.confirmSellAll = true;
    else if (argument === "--json") options.json = true;
    else if (argument === "--config") options.configPath = next();
    else if (argument === "--help" || argument === "-h") options.help = true;
    else throw new Error(`未知参数：${argument}`);
  }
  return options;
}

function printHelp() {
  console.log(`用法：
  npm run trade:quote -- --output-mint <mint> --amount-raw <最小单位数量>
  npm run trade:test -- --user-public-key <钱包地址>
  npm run sell-all -- --input-mint <要全部卖出的mint> --slippage-bps 2000 --max-priority-fee-lamports 10000000 --confirm-sell-all

默认测试：用 0.001 SOL（1000000 lamports）询价兑换 Tibo。
trade:test 只获取报价并生成未签名交易，不签名、不发送、不广播。
sell-all 必须通过 --input-mint 明确指定要全部卖出的代币；必须显式提供滑点和 --confirm-sell-all。

可选参数：
  --input-mint <mint>
  --output-mint <mint>
  --amount-raw <integer>
  --slippage-bps <0-5000>（默认读取 trade.slippageBps）
  --max-priority-fee-lamports <integer>
  --user-public-key <Solana address>
  --confirm-sell-all
  --json
`);
}

function summarizeQuote(quote) {
  return {
    inputMint: quote.inputMint,
    inAmountRaw: quote.inAmount,
    outputMint: quote.outputMint,
    outAmountRaw: quote.outAmount,
    minimumOutputAmountRaw: quote.otherAmountThreshold,
    swapMode: quote.swapMode,
    slippageBps: quote.slippageBps,
    priceImpactPct: quote.priceImpactPct,
    route: (quote.routePlan || [])
      .map((item) => item.swapInfo?.label)
      .filter(Boolean),
    contextSlot: quote.contextSlot,
    timeTaken: quote.timeTaken,
    swapUsdValue: quote.swapUsdValue,
  };
}

function printHuman(summary, buildSummary) {
  console.log("LimeFinance SOL 交易接口安全测试");
  console.log("模式：只读报价 + 生成未签名交易");
  console.log(`输入：${summary.inAmountRaw}（最小单位） ${summary.inputMint}`);
  console.log(`输出：${summary.outAmountRaw}（最小单位） ${summary.outputMint}`);
  console.log(`最低输出：${summary.minimumOutputAmountRaw}（最小单位）`);
  console.log(`滑点：${summary.slippageBps} bps`);
  console.log(`价格影响：${summary.priceImpactPct}%`);
  console.log(`路由：${summary.route.join(" -> ") || "未知"}`);
  console.log(`报价 slot：${summary.contextSlot}`);
  if (buildSummary) {
    console.log("");
    console.log("未签名交易：生成成功");
    console.log(`交易类型：${buildSummary.transactionType}`);
    console.log(`序列化大小：${buildSummary.serializedBytes} bytes`);
    console.log(`指令数：${buildSummary.instructionCount ?? "未知"}`);
    console.log("状态：未签名、未发送，不代表已经成交。");
  }
}

async function main() {
  const command = process.argv[2] || "test";
  const options = parseArgs(process.argv.slice(3));
  if (options.help) return printHelp();
  if (!["quote", "test", "sell-all"].includes(command)) {
    throw new Error("只支持 quote、test 或 sell-all");
  }

  const config = await loadConfig(options.configPath);
  const trade = config.trade;
  const slippageBps = options.slippageBps ?? trade.slippageBps;
  const maxPriorityFeeLamports =
    options.maxPriorityFeeLamports ?? trade.maxPriorityFeeLamports;
  if (command === "sell-all") {
    await sellAllToken({
      config,
      options: { ...options, slippageBps, maxPriorityFeeLamports },
    });
    return;
  }

  const quote = await getJupiterQuote({
    inputMint: options.inputMint,
    outputMint: options.outputMint,
    amountRaw: options.amountRaw,
    slippageBps,
    apiKey: config.jupiterApiKey,
  });
  const summary = summarizeQuote(quote);
  let buildSummary;
  if (command === "test") {
    const userPublicKey = options.userPublicKey || config.walletAddress;
    if (!userPublicKey) {
      throw new Error("trade:test 需要 --user-public-key 或配置 walletAddress");
    }
    const built = await buildUnsignedJupiterSwap({
      quoteResponse: quote,
      userPublicKey,
      apiKey: config.jupiterApiKey,
      priorityLevel: trade.priorityLevel,
      maxPriorityFeeLamports,
    });
    buildSummary = inspectUnsignedTransaction(built.swapTransaction);
    buildSummary.simulationError = built.simulationError || null;
    buildSummary.lastValidBlockHeight = built.lastValidBlockHeight;
    buildSummary.prioritizationFeeLamports = built.prioritizationFeeLamports;
  }

  if (options.json) {
    console.log(JSON.stringify({ quote: summary, unsignedTransaction: buildSummary }, null, 2));
  } else {
    printHuman(summary, buildSummary);
  }
}

async function sellAllToken({ config, options }) {
  if (!options.confirmSellAll) {
    throw new Error("真实卖出必须显式添加 --confirm-sell-all");
  }
  if (!options.inputMintProvided) {
    throw new Error("真实卖出必须通过 --input-mint 明确指定要全部卖出的代币 mint");
  }
  if (!options.slippageBpsProvided) {
    console.warn(
      `未显式指定 --slippage-bps，使用配置值 ${options.slippageBps} bps（${
        options.slippageBps / 100
      }%）`,
    );
  }
  if (config.network !== "mainnet-beta") {
    throw new Error("卖出流程只允许 mainnet-beta");
  }

  const { publicKey, keypair } = await resolveWallet(config);
  if (!keypair) {
    throw new Error(
      "未配置私钥。请在本机 config.local.json 配置 privateKeyBase58 或 keypairPath，不要粘贴到对话中",
    );
  }
  const connection = new Connection(config.rpcUrl, config.commitment);
  const report = await scanWallet({
    connection,
    publicKey,
    commitment: config.commitment,
    includeZeroBalances: false,
    network: config.network,
  });
  const token = report.tokens.find((item) => item.mint === options.inputMint);
  if (!token || token.amountRaw === "0") {
    throw new Error(`当前钱包没有可卖出的代币余额：${options.inputMint}`);
  }
  if (token.tokenAccounts.length !== 1) {
    throw new Error("目标代币分布在多个 token 账户，已停止以避免只卖出部分余额");
  }

  const lamports = await connection.getBalance(publicKey, config.commitment);
  if (lamports < 5000) {
    throw new Error(
      `SOL 余额不足以支付基础交易费（当前 ${lamports} lamports）；请先转入少量 SOL`,
    );
  }

  const quote = await getJupiterQuote({
    inputMint: options.inputMint,
    outputMint: SOL_MINT,
    amountRaw: token.amountRaw,
    slippageBps: options.slippageBps,
    apiKey: config.jupiterApiKey,
  });
  const built = await buildUnsignedJupiterSwap({
    quoteResponse: quote,
    userPublicKey: publicKey.toBase58(),
    apiKey: config.jupiterApiKey,
    priorityLevel: config.trade.priorityLevel,
    maxPriorityFeeLamports: options.maxPriorityFeeLamports,
  });
  if (built.simulationError) {
    throw new Error(`Jupiter 模拟失败：${JSON.stringify(built.simulationError)}`);
  }

  const result = await signAndSendJupiterSwap({
    serializedTransaction: built.swapTransaction,
    keypair,
    connection,
    lastValidBlockHeight: built.lastValidBlockHeight,
    commitment: config.commitment,
  });
  const output = {
    action: "sell-all-token",
    inputMint: options.inputMint,
    inputAmountRaw: token.amountRaw,
    expectedOutputLamports: quote.outAmount,
    minimumOutputLamports: quote.otherAmountThreshold,
    slippageBps: quote.slippageBps,
    priceImpactPct: quote.priceImpactPct,
    route: (quote.routePlan || [])
      .map((item) => item.swapInfo?.label)
      .filter(Boolean),
    prioritizationFeeLamports: built.prioritizationFeeLamports ?? 0,
    signature: result.signature,
  };
  if (options.json) console.log(JSON.stringify(output, null, 2));
  else {
    console.log("指定代币全仓卖出已确认上链");
    console.log(`mint：${output.inputMint}`);
    console.log(`数量 raw：${output.inputAmountRaw}`);
    console.log(`实际交易签名：${output.signature}`);
    console.log(`预计输出 lamports：${output.expectedOutputLamports}`);
    console.log(`最低输出 lamports：${output.minimumOutputLamports}`);
    console.log(`优先费：${output.prioritizationFeeLamports} lamports`);
  }
}

main().catch((error) => {
  console.error(`交易测试失败：${error instanceof Error ? error.message : "未知错误"}`);
  process.exitCode = 1;
});
