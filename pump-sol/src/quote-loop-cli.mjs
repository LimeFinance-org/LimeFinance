import { loadConfig } from "./config.mjs";
import { SOL_MINT, getJupiterQuote } from "./trading.mjs";

const QUOTE_INTERVAL_MS = 1_200;
const TEST_DURATION_MS = 120_000;

function parseArgs(argv) {
  const options = {};
  for (let index = 0; index < argv.length; index += 1) {
    const argument = argv[index];
    const next = () => {
      const value = argv[++index];
      if (value === undefined) throw new Error(`${argument} 后需要参数`);
      return value;
    };
    if (argument === "--input-mint") options.inputMint = next();
    else if (argument === "--amount-raw") options.amountRaw = next();
    else if (argument === "--config") options.configPath = next();
    else throw new Error(`未知参数：${argument}`);
  }
  if (!options.inputMint) throw new Error("必须提供 --input-mint");
  if (!/^\d+$/.test(options.amountRaw || "") || BigInt(options.amountRaw) <= 0n) {
    throw new Error("必须提供正整数 --amount-raw");
  }
  return options;
}

function sleep(milliseconds) {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

async function main() {
  const options = parseArgs(process.argv.slice(2));
  const config = await loadConfig(options.configPath);
  if (!config.jupiterApiKey) {
    throw new Error("未配置 jupiterApiKey，不能执行 1200ms 报价测试");
  }

  const startedAt = Date.now();
  let nextQuoteAt = startedAt;
  let attempts = 0;
  let successes = 0;
  let failures = 0;
  let lastQuote;
  const errors = [];

  console.log(
    `开始 2 分钟只读报价测试：间隔 ${QUOTE_INTERVAL_MS}ms；不会签名或广播交易`,
  );
  while (Date.now() - startedAt < TEST_DURATION_MS) {
    attempts += 1;
    const requestStartedAt = Date.now();
    try {
      lastQuote = await getJupiterQuote({
        inputMint: options.inputMint,
        outputMint: SOL_MINT,
        amountRaw: options.amountRaw,
        slippageBps: config.trade.slippageBps,
        apiKey: config.jupiterApiKey,
      });
      successes += 1;
      console.log(
        `[${new Date().toLocaleTimeString("zh-CN", { hour12: false })}] #${attempts} 成功；耗时 ${
          Date.now() - requestStartedAt
        }ms；预计 ${lastQuote.outAmount} lamports；最低 ${lastQuote.otherAmountThreshold} lamports`,
      );
    } catch (error) {
      failures += 1;
      const message = error instanceof Error ? error.message : "未知错误";
      errors.push({ attempt: attempts, message });
      console.error(
        `[${new Date().toLocaleTimeString("zh-CN", { hour12: false })}] #${attempts} 失败：${message}`,
      );
    }

    nextQuoteAt += QUOTE_INTERVAL_MS;
    await sleep(Math.max(0, nextQuoteAt - Date.now()));
  }

  const summary = {
    durationMs: Date.now() - startedAt,
    intervalMs: QUOTE_INTERVAL_MS,
    attempts,
    successes,
    failures,
    lastExpectedOutputLamports: lastQuote?.outAmount,
    lastMinimumOutputLamports: lastQuote?.otherAmountThreshold,
    errors,
  };
  console.log(`测试汇总：${JSON.stringify(summary)}`);
  if (failures > 0) process.exitCode = 1;
}

main().catch((error) => {
  console.error(`报价压力测试失败：${error instanceof Error ? error.message : "未知错误"}`);
  process.exitCode = 1;
});
