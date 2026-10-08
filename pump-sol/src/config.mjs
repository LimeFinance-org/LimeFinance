import fs from "node:fs/promises";
import path from "node:path";

const DEFAULT_CONFIG_NAME = "config.local.json";
const DEFAULT_NETWORK = "mainnet-beta";
const DEFAULT_COMMITMENT = "confirmed";
const NEW_TOKEN_DETECTION_INTERVAL_MS = 1_000;
const TOKEN_QUOTE_INTERVAL_MS = 1_200;
const SELL_RETRY_COOLDOWN_MS = 1_000;

function nonEmpty(value) {
  return typeof value === "string" && value.trim().length > 0;
}

function asBoolean(value, fallback) {
  if (value === undefined || value === null || value === "") return fallback;
  if (typeof value === "boolean") return value;
  if (typeof value === "string") return value.toLowerCase() === "true";
  return Boolean(value);
}

function asNumber(value, fallback) {
  if (value === undefined || value === null || value === "") return fallback;
  const number = Number(value);
  return Number.isFinite(number) ? number : fallback;
}

function boundedInteger(value, fallback, minimum, maximum, label) {
  const number = asNumber(value, fallback);
  if (!Number.isInteger(number) || number < minimum || number > maximum) {
    throw new Error(`${label} 必须是 ${minimum} 到 ${maximum} 之间的整数`);
  }
  return number;
}

export async function loadConfig(explicitPath) {
  const packagedDefaultConfig =
    process.pkg && process.execPath
      ? path.join(path.dirname(process.execPath), DEFAULT_CONFIG_NAME)
      : DEFAULT_CONFIG_NAME;
  const configPath = path.resolve(
    explicitPath || process.env.LIME_SOL_CONFIG || packagedDefaultConfig,
  );

  let fileConfig = {};
  try {
    const raw = await fs.readFile(configPath, "utf8");
    fileConfig = JSON.parse(raw);
  } catch (error) {
    if (error.code !== "ENOENT") {
      throw new Error(`无法读取配置文件：${configPath}`);
    }
    if (explicitPath || process.env.LIME_SOL_CONFIG) {
      throw new Error(`配置文件不存在：${configPath}`);
    }
  }

  const network =
    process.env.SOLANA_NETWORK || fileConfig.network || DEFAULT_NETWORK;
  if (!new Set(["mainnet-beta", "devnet"]).has(network)) {
    throw new Error("network 只能是 mainnet-beta 或 devnet");
  }

  const commitment =
    process.env.SOLANA_COMMITMENT ||
    fileConfig.commitment ||
    DEFAULT_COMMITMENT;
  if (!new Set(["processed", "confirmed", "finalized"]).has(commitment)) {
    throw new Error("commitment 只能是 processed、confirmed 或 finalized");
  }

  const defaultRpc =
    network === "devnet"
      ? "https://api.devnet.solana.com"
      : "https://api.mainnet-beta.solana.com";

  const fileTrade =
    fileConfig.trade && typeof fileConfig.trade === "object"
      ? fileConfig.trade
      : {};
  const fileMonitor =
    fileConfig.monitor && typeof fileConfig.monitor === "object"
      ? fileConfig.monitor
      : {};

  const tradeSlippageBps = boundedInteger(
    process.env.LIME_TRADE_SLIPPAGE_BPS ?? fileTrade.slippageBps,
    2000,
    0,
    5000,
    "trade.slippageBps",
  );
  const priorityLevel =
    process.env.LIME_PRIORITY_LEVEL || fileTrade.priorityLevel || "veryHigh";
  if (!new Set(["medium", "high", "veryHigh"]).has(priorityLevel)) {
    throw new Error("trade.priorityLevel 只能是 medium、high 或 veryHigh");
  }
  const maxPriorityFeeLamports = boundedInteger(
    process.env.LIME_MAX_PRIORITY_FEE_LAMPORTS ??
      fileTrade.maxPriorityFeeLamports,
    10_000_000,
    0,
    10_000_000,
    "trade.maxPriorityFeeLamports",
  );

  const config = {
    ...fileConfig,
    configPath,
    network,
    commitment,
    rpcUrl: process.env.SOLANA_RPC_URL || fileConfig.rpcUrl || defaultRpc,
    walletAddress:
      process.env.WALLET_ADDRESS || fileConfig.walletAddress || "",
    keypairPath:
      process.env.SOLANA_KEYPAIR_PATH || fileConfig.keypairPath || "",
    privateKeyBase58:
      process.env.SOLANA_PRIVATE_KEY_B58 ||
      fileConfig.privateKeyBase58 ||
      "",
    includePrices: asBoolean(
      process.env.INCLUDE_PRICES,
      asBoolean(fileConfig.includePrices, true),
    ),
    priceSource:
      process.env.PRICE_SOURCE || fileConfig.priceSource || "pumpfun",
    includeZeroBalances: asBoolean(
      process.env.INCLUDE_ZERO_BALANCES,
      asBoolean(fileConfig.includeZeroBalances, false),
    ),
    includeHistory: asBoolean(
      process.env.INCLUDE_HISTORY,
      asBoolean(fileConfig.includeHistory, true),
    ),
    historyLimit: Math.min(
      Math.max(
        Number(process.env.HISTORY_LIMIT || fileConfig.historyLimit || 100),
        1,
      ),
      1000,
    ),
    historyEventsLimit: Math.min(
      Math.max(
        Number(
          process.env.HISTORY_EVENTS_LIMIT || fileConfig.historyEventsLimit || 20,
        ),
        1,
      ),
      100,
    ),
    jupiterApiKey:
      process.env.JUPITER_API_KEY || fileConfig.jupiterApiKey || "",
    trade: {
      slippageBps: tradeSlippageBps,
      priorityLevel,
      maxPriorityFeeLamports,
    },
    monitor: {
      enabled: asBoolean(
        process.env.LIME_MONITOR_ENABLED,
        asBoolean(fileMonitor.enabled, false),
      ),
      newTokenDetectionIntervalMs: NEW_TOKEN_DETECTION_INTERVAL_MS,
      quoteIntervalMs: TOKEN_QUOTE_INTERVAL_MS,
      profitTargetUsd: asNumber(
        process.env.LIME_MONITOR_PROFIT_TARGET_USD ??
          fileMonitor.profitTargetUsd,
        30,
      ),
      issuanceCostBudgetUsd: asNumber(
        process.env.LIME_MONITOR_ISSUANCE_COST_USD ??
          fileMonitor.issuanceCostBudgetUsd,
        8,
      ),
      dryRun: asBoolean(
        process.env.LIME_MONITOR_DRY_RUN,
        asBoolean(fileMonitor.dryRun, true),
      ),
      cooldownMs: SELL_RETRY_COOLDOWN_MS,
      logPath: fileMonitor.logPath || "monitor.log",
      statePath: fileMonitor.statePath || "monitor-state.json",
    },
  };

  if (!nonEmpty(config.rpcUrl)) {
    throw new Error("rpcUrl 不能为空");
  }
  if (!new Set(["binance", "pumpfun", "jupiter"]).has(config.priceSource)) {
    throw new Error("priceSource 只能是 binance、pumpfun 或 jupiter");
  }
  if (!Number.isFinite(config.monitor.profitTargetUsd) || config.monitor.profitTargetUsd <= 0) {
    throw new Error("monitor.profitTargetUsd 必须是大于 0 的数字");
  }
  if (
    !Number.isFinite(config.monitor.issuanceCostBudgetUsd) ||
    config.monitor.issuanceCostBudgetUsd < 0
  ) {
    throw new Error("monitor.issuanceCostBudgetUsd 必须是非负数字");
  }

  return config;
}
