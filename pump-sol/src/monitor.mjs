import fs from "node:fs/promises";
import path from "node:path";
import {
  AccountLayout,
  TOKEN_2022_PROGRAM_ID,
  TOKEN_PROGRAM_ID,
} from "@solana/spl-token";
import { Connection, PublicKey } from "@solana/web3.js";
import { loadConfig } from "./config.mjs";
import { resolveWallet } from "./keypair.mjs";
import {
  SOL_MINT,
  buildUnsignedJupiterSwap,
  getJupiterQuote,
  signAndSendJupiterSwap,
} from "./trading.mjs";

const BINANCE_SOL_PRICE_URL =
  "https://web3.binance.com/bapi/defi/v4/public/wallet-direct/buw/wallet/market/token/dynamic/info/ai?chainId=CT_501&contractAddress=";
const JUPITER_PRICE_URL = "https://api.jup.ag/price/v3";
const TOKEN_PROGRAMS = [
  [TOKEN_PROGRAM_ID, "spl-token"],
  [TOKEN_2022_PROGRAM_ID, "spl-token-2022"],
];
const RPC_RECONCILE_INTERVAL_MS = 10_000;

function sleep(milliseconds) {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

function nowIso() {
  return new Date().toISOString();
}

function asFiniteNumber(value) {
  const number = Number(value);
  return Number.isFinite(number) ? number : undefined;
}

function formatUsd(value) {
  if (!Number.isFinite(value)) return "未知";
  return `$${value.toFixed(value < 1 ? 8 : 2)}`;
}

function shortMint(mint) {
  return `${mint.slice(0, 6)}...${mint.slice(-5)}`;
}

function safeBigInt(value) {
  try {
    return BigInt(value);
  } catch {
    return 0n;
  }
}

function sameAddress(left, right) {
  return String(left || "").trim() === String(right || "").trim();
}

function publicKeyString(value) {
  if (typeof value === "string" && value) return value;
  if (value && typeof value.toBase58 === "function") return value.toBase58();
  throw new Error("Token 账户通知缺少有效的账户地址");
}

async function fetchJson(url, { headers = {}, timeoutMs = 5000 } = {}) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(url, {
      headers: {
        Accept: "application/json",
        "User-Agent": "limefinance-pump-sol/1.0",
        ...headers,
      },
      signal: controller.signal,
    });
    const text = await response.text();
    let data;
    try {
      data = text ? JSON.parse(text) : undefined;
    } catch {
      throw new Error(`接口返回了无法解析的 JSON（HTTP ${response.status}）`);
    }
    if (!response.ok) {
      throw new Error(`接口请求失败：HTTP ${response.status}`);
    }
    return data;
  } finally {
    clearTimeout(timeout);
  }
}

function parsedTokenAccount(accountKey, accountInfo) {
  const address = publicKeyString(accountKey);
  const parsed = accountInfo?.data?.parsed;
  const info = parsed?.info;
  const tokenAmount = info?.tokenAmount;
  if (parsed?.type === "account" && info?.mint && tokenAmount) {
    return {
      address,
      mint: info.mint,
      amountRaw: String(tokenAmount.amount),
      decimals: Number(tokenAmount.decimals),
      owner: info.owner,
    };
  }

  // web3.js 1.x program-account subscriptions are decoded internally as
  // base64/Buffer account data. Asking the RPC for jsonParsed makes the SDK's
  // own notification validator throw before our callback can run. Hydration
  // still uses parsed JSON, while realtime updates are decoded here.
  const data = accountInfo?.data;
  const bytes = Buffer.isBuffer(data)
    ? data
    : data instanceof Uint8Array
      ? Buffer.from(data)
      : null;
  if (!bytes || bytes.length < AccountLayout.span) return null;
  const raw = AccountLayout.decode(bytes.subarray(0, AccountLayout.span));
  return {
    address,
    mint: raw.mint.toBase58(),
    amountRaw: raw.amount.toString(),
    decimals: undefined,
    owner: raw.owner.toBase58(),
  };
}

export class WalletTokenTracker {
  constructor({ connection, owner, commitment }) {
    this.connection = connection;
    this.owner = owner;
    this.commitment = commitment;
    this.accounts = new Map();
    this.subscriptionIds = [];
    this.subscriptionErrors = [];
    this.revision = 0;
  }

  setAccount(accountKey, accountInfo) {
    const address = publicKeyString(accountKey);
    const parsed = parsedTokenAccount(accountKey, accountInfo);
    if (!parsed || !sameAddress(parsed.owner, this.owner.toBase58())) {
      this.accounts.delete(address);
      this.revision += 1;
      return;
    }
    const previous = this.accounts.get(parsed.address);
    if (
      parsed.decimals === undefined &&
      previous?.mint === parsed.mint &&
      previous.decimals !== undefined
    ) {
      parsed.decimals = previous.decimals;
    }
    this.accounts.set(parsed.address, parsed);
    this.revision += 1;
  }

  async hydrate() {
    // Query the two token programs sequentially so a public RPC does not see
    // two expensive owner scans arrive at exactly the same instant.
    const revisionAtStart = this.revision;
    const snapshots = [];
    for (const [programId] of TOKEN_PROGRAMS) {
      snapshots.push(
        await this.connection.getParsedTokenAccountsByOwner(
          this.owner,
          { programId },
          this.commitment,
        ),
      );
    }
    const next = new Map();
    for (const snapshot of snapshots) {
      for (const account of snapshot.value || []) {
        const parsed = parsedTokenAccount(account.pubkey, account.account);
        if (!parsed || !sameAddress(parsed.owner, this.owner.toBase58())) continue;
        next.set(parsed.address, parsed);
      }
    }
    // Do not let a slower RPC snapshot overwrite a fresher WebSocket update
    // that arrived while the two owner scans were in flight.
    if (this.revision === revisionAtStart) this.accounts = next;
    return this.holdings();
  }

  subscribe() {
    for (const [programId] of TOKEN_PROGRAMS) {
      try {
        const subscriptionId = this.connection.onProgramAccountChange(
          programId,
          (notification) => {
            try {
              const accountId = notification?.accountId ?? notification?.pubkey;
              const accountInfo =
                notification?.accountInfo ?? notification?.account;
              if (!accountId || !accountInfo) {
                throw new Error("实时 Token 账户通知格式不完整");
              }
              this.setAccount(accountId, accountInfo);
            } catch (error) {
              this.subscriptionErrors.push(
                error instanceof Error ? error.message : "实时账户更新解析失败",
              );
            }
          },
          {
            commitment: this.commitment,
            filters: [
              {
                memcmp: {
                  offset: 32,
                  bytes: this.owner.toBase58(),
                },
              },
            ],
          },
        );
        this.subscriptionIds.push(subscriptionId);
      } catch (error) {
        this.subscriptionErrors.push(
          error instanceof Error ? error.message : "无法创建账户订阅",
        );
      }
    }
    return this.subscriptionIds.length;
  }

  consumeErrors() {
    return this.subscriptionErrors.splice(0, this.subscriptionErrors.length);
  }

  holdings() {
    const byMint = new Map();
    for (const account of this.accounts.values()) {
      const amountRaw = safeBigInt(account.amountRaw);
      if (amountRaw <= 0n) continue;
      const existing = byMint.get(account.mint) || {
        mint: account.mint,
        decimals: account.decimals,
        amountRaw: 0n,
        tokenAccounts: [],
      };
      if (existing.decimals === undefined && account.decimals !== undefined) {
        existing.decimals = account.decimals;
      }
      existing.amountRaw += amountRaw;
      existing.tokenAccounts.push({
        address: account.address,
        amountRaw: account.amountRaw,
        decimals: account.decimals,
      });
      byMint.set(account.mint, existing);
    }
    return [...byMint.values()];
  }

  holding(mint) {
    return this.holdings().find((item) => item.mint === mint);
  }

  async close() {
    await Promise.all(
      this.subscriptionIds.map((id) =>
        this.connection.removeProgramAccountChangeListener(id).catch(() => {}),
      ),
    );
    this.subscriptionIds = [];
  }
}

class SolUsdPriceOracle {
  constructor({ config }) {
    this.config = config;
    this.cached = undefined;
    this.cachedAt = 0;
  }

  async get() {
    if (this.cached !== undefined && Date.now() - this.cachedAt < 1_000) {
      return this.cached;
    }

    let value;
    if (this.config.priceSource === "binance") {
      try {
        const data = await fetchJson(
          `${BINANCE_SOL_PRICE_URL}${encodeURIComponent(SOL_MINT)}`,
          { headers: { "Accept-Encoding": "identity" } },
        );
        if (data?.code === "000000") value = asFiniteNumber(data.data?.price);
      } catch {
        // Fall through to Jupiter below.
      }
    }

    if (value === undefined) {
      try {
        const url = `${JUPITER_PRICE_URL}?ids=${encodeURIComponent(SOL_MINT)}`;
        const data = await fetchJson(url, {
          headers: this.config.jupiterApiKey
            ? { "x-api-key": this.config.jupiterApiKey }
            : {},
        });
        value = asFiniteNumber(data?.[SOL_MINT]?.usdPrice);
      } catch {
        value = undefined;
      }
    }

    if (value !== undefined && value > 0) {
      this.cached = value;
      this.cachedAt = Date.now();
    }
    return value;
  }
}

function resolveStatePath(config) {
  return path.resolve(path.dirname(config.configPath), config.monitor.statePath);
}

function resolveLogPath(config) {
  return path.resolve(path.dirname(config.configPath), config.monitor.logPath);
}

async function loadMonitorState(config) {
  const statePath = resolveStatePath(config);
  try {
    const raw = await fs.readFile(statePath, "utf8");
    const parsed = JSON.parse(raw);
    return {
      version: 2,
      updatedAt: parsed.updatedAt || null,
      activeMint:
        typeof parsed.activeMint === "string" && parsed.activeMint
          ? parsed.activeMint
          : null,
      activeMode:
        parsed.activeMode === "live" || parsed.activeMode === "dry-run"
          ? parsed.activeMode
          : null,
      tokens: parsed.tokens && typeof parsed.tokens === "object" ? parsed.tokens : {},
    };
  } catch (error) {
    if (error.code !== "ENOENT") {
      throw new Error(`无法读取监控状态文件：${statePath}`);
    }
    return {
      version: 2,
      updatedAt: null,
      activeMint: null,
      activeMode: null,
      tokens: {},
    };
  }
}

async function saveMonitorState(config, state) {
  const statePath = resolveStatePath(config);
  state.updatedAt = nowIso();
  await fs.writeFile(statePath, `${JSON.stringify(state, null, 2)}\n`, "utf8");
}

function estimatedValues({ minimumOutputLamports, solUsdPrice, state, config }) {
  const minimumSellValueUsd =
    (Number(minimumOutputLamports) / 1e9) * solUsdPrice;
  const initialPurchaseCostUsd = asFiniteNumber(state.initialPurchaseCostUsd) || 0;
  const grossProfitUsd = minimumSellValueUsd - initialPurchaseCostUsd;
  const estimatedNetProfitUsd =
    grossProfitUsd - config.monitor.issuanceCostBudgetUsd;
  return {
    minimumSellValueUsd,
    initialPurchaseCostUsd,
    grossProfitUsd,
    estimatedNetProfitUsd,
  };
}

export class PumpFunMonitor {
  constructor({ config, publicKey, keypair, live = false, confirm = false }) {
    this.config = config;
    this.publicKey = publicKey;
    this.keypair = keypair;
    this.live = live;
    this.confirm = confirm;
    this.connection = new Connection(config.rpcUrl, config.commitment);
    this.tracker = new WalletTokenTracker({
      connection: this.connection,
      owner: publicKey,
      commitment: config.commitment,
    });
    this.priceOracle = new SolUsdPriceOracle({ config });
    this.state = null;
    this.baselineMints = new Set();
    this.baselineCapturedAt = null;
    this.lastLogAt = new Map();
    this.logPath = resolveLogPath(config);
    this.logWriteQueue = Promise.resolve();
    this.nextDiscoveryAt = 0;
    this.nextReconcileAt = Date.now() + RPC_RECONCILE_INTERVAL_MS;
    this.discoveryChecks = 0;
    this.subscriptionCount = 0;
    this.activeMint = null;
    this.activeState = null;
    this.stopping = false;
  }

  log(message) {
    const line = `[${new Date().toLocaleTimeString("zh-CN", { hour12: false })}] ${message}`;
    console.log(line);
    this.logWriteQueue = this.logWriteQueue
      .then(() => fs.appendFile(this.logPath, `${line}\n`, "utf8"))
      .catch(() => {});
  }

  logThrottled(key, message, intervalMs = 5_000) {
    const now = Date.now();
    if (now - (this.lastLogAt.get(key) || 0) < intervalMs) return;
    this.lastLogAt.set(key, now);
    this.log(message);
  }

  async initialise() {
    this.state = await loadMonitorState(this.config);
    await this.tracker.hydrate();
    const baselineHoldings = this.tracker.holdings();
    this.baselineMints = new Set(baselineHoldings.map((holding) => holding.mint));
    this.baselineCapturedAt = nowIso();
    this.nextReconcileAt = Date.now() + RPC_RECONCILE_INTERVAL_MS;

    const currentMode = this.live ? "live" : "dry-run";
    const resumableMint =
      this.state.activeMode === currentMode ? this.state.activeMint : null;
    const resumableHolding = resumableMint
      ? baselineHoldings.find((holding) => holding.mint === resumableMint)
      : null;
    const resumableState = resumableMint
      ? this.state.tokens[resumableMint]
      : null;
    if (
      resumableHolding &&
      resumableState &&
      resumableState.status !== "sold"
    ) {
      resumableState.selling = false;
      this.activeMint = resumableMint;
      this.activeState = resumableState;
    } else if (resumableMint) {
      this.state.activeMint = null;
      this.state.activeMode = null;
      await saveMonitorState(this.config, this.state);
    }

    const subscriptions = this.tracker.subscribe();
    this.subscriptionCount = subscriptions;
    this.log(`钱包监控地址：${this.publicKey.toBase58()}`);
    this.log(
      `已记录启动时持仓：${this.baselineMints.size} 个 mint；除状态文件记录的未完成目标外，这些代币不会触发本次监控的自动卖出`,
    );
    this.log(
      `新币检测间隔：${this.config.monitor.newTokenDetectionIntervalMs}ms；锁定新币后报价间隔：${
        this.config.monitor.quoteIntervalMs
      }ms（程序固定，不读取配置）；只处理启动后的第一个新 Token mint；新币检测使用实时订阅缓存`,
    );
    this.log(
      `触发口径：最低可执行卖出所得 - 已记录初始买入成本 ≥ ${formatUsd(
        this.config.monitor.profitTargetUsd,
      )}；发币成本预算 ${formatUsd(
        this.config.monitor.issuanceCostBudgetUsd,
      )} 仅用于净利润估算`,
    );
    this.log(
      `交易参数：滑点 ${this.config.trade.slippageBps / 100}%；优先费 ${
        this.config.trade.priorityLevel
      } 动态上限 ${this.config.trade.maxPriorityFeeLamports / 1e9} SOL；卖出失败冷却 ${
        this.config.monitor.cooldownMs
      }ms 后自动重试`,
    );
    this.log(
      this.live
        ? "模式：实盘；满足阈值后会签名并广播全部卖出交易"
        : "模式：dry-run；只报价和生成未签名交易，不会签名、发送或广播",
    );
    if (subscriptions === 0) {
      this.log(
        `WebSocket 账户订阅不可用，将每 ${RPC_RECONCILE_INTERVAL_MS / 1000} 秒使用 RPC 补扫；公共 RPC 可能限流`,
      );
    } else {
      this.log(
        `已建立 ${subscriptions} 个 Token 账户实时订阅，并每 ${RPC_RECONCILE_INTERVAL_MS / 1000} 秒进行一次低频 RPC 补扫`,
      );
    }
    if (this.activeMint) {
      this.log(
        `已从状态文件恢复未完成目标 ${shortMint(this.activeMint)}；继续按 ${this.config.monitor.quoteIntervalMs}ms 间隔监控，不会把它当作普通启动持仓跳过`,
      );
    }
  }

  async discoverFirstNewToken() {
    const holdings = this.tracker.holdings();
    for (const holding of holdings) {
      if (holding.mint === SOL_MINT) continue;
      if (this.baselineMints.has(holding.mint)) continue;

      let tokenState = this.state.tokens[holding.mint];
      if (!tokenState) {
        tokenState = {
          mint: holding.mint,
          decimals: holding.decimals,
          firstSeenAt: nowIso(),
          initialAmountRaw: holding.amountRaw.toString(),
          initialPurchaseCostUsd: 0,
          status: "watching",
          lastTriggerAt: null,
          soldSignature: null,
          sellAttemptCount: 0,
        };
        this.state.tokens[holding.mint] = tokenState;
        this.log(`发现启动后新出现的代币：${shortMint(holding.mint)}`);
      }

      if (tokenState.status === "sold") continue;
      this.state.activeMint = holding.mint;
      this.state.activeMode = this.live ? "live" : "dry-run";
      await saveMonitorState(this.config, this.state);
      return { holding, state: tokenState };
    }
    return null;
  }

  async quoteHolding(candidate) {
    const { holding, state } = candidate;
    const quote = await getJupiterQuote({
      inputMint: holding.mint,
      outputMint: SOL_MINT,
      amountRaw: holding.amountRaw.toString(),
      slippageBps: this.config.trade.slippageBps,
      apiKey: this.config.jupiterApiKey,
    });
    const minimumOutputLamports = safeBigInt(
      quote.otherAmountThreshold || quote.outAmount,
    );
    if (minimumOutputLamports <= 0n) {
      throw new Error("Jupiter 报价没有有效的最低输出");
    }
    const solUsdPrice = await this.priceOracle.get();
    if (!solUsdPrice) {
      throw new Error("暂时无法取得 SOL/USD 价格，跳过利润判断");
    }
    const values = estimatedValues({
      minimumOutputLamports,
      solUsdPrice,
      state,
      config: this.config,
    });
    return {
      quote,
      minimumOutputLamports,
      solUsdPrice,
      ...values,
    };
  }

  async executeSale(candidate, initialEvaluation) {
    const { holding, state } = candidate;
    const now = Date.now();
    if (state.selling || now < (state.cooldownUntil || 0)) return;
    state.selling = true;
    state.cooldownUntil = now + this.config.monitor.cooldownMs;
    state.sellAttemptCount = (Number(state.sellAttemptCount) || 0) + 1;
    const attemptNumber = state.sellAttemptCount;

    try {
      await this.tracker.hydrate();
      const freshHolding = this.tracker.holding(holding.mint);
      if (!freshHolding || freshHolding.amountRaw <= 0n) {
        this.log(`触发后余额已变为 0，取消 ${shortMint(holding.mint)} 卖出`);
        return;
      }
      if (freshHolding.tokenAccounts.length !== 1) {
        this.log(
          `${shortMint(holding.mint)} 分布在 ${freshHolding.tokenAccounts.length} 个 Token 账户，拒绝自动卖出以避免只卖出部分余额`,
        );
        return;
      }

      const finalCandidate = { ...candidate, holding: freshHolding };
      const finalEvaluation = await this.quoteHolding(finalCandidate);
      if (
        finalEvaluation.grossProfitUsd < this.config.monitor.profitTargetUsd
      ) {
        this.log(
          `${shortMint(holding.mint)} 重新报价后未达到阈值：最低卖出 ${formatUsd(
            finalEvaluation.minimumSellValueUsd,
          )}`,
        );
        return;
      }

      const built = await buildUnsignedJupiterSwap({
        quoteResponse: finalEvaluation.quote,
        userPublicKey: this.publicKey.toBase58(),
        apiKey: this.config.jupiterApiKey,
        priorityLevel: this.config.trade.priorityLevel,
        maxPriorityFeeLamports: this.config.trade.maxPriorityFeeLamports,
      });
      if (built.simulationError) {
        throw new Error(`Jupiter 模拟失败：${JSON.stringify(built.simulationError)}`);
      }

      const dynamicFee = built.prioritizationFeeLamports ?? 0;
      if (!this.live) {
        state.lastTriggerAt = nowIso();
        state.lastDryRun = {
          at: nowIso(),
          amountRaw: freshHolding.amountRaw.toString(),
          minimumOutputLamports: finalEvaluation.minimumOutputLamports.toString(),
          minimumSellValueUsd: finalEvaluation.minimumSellValueUsd,
          estimatedNetProfitUsd: finalEvaluation.estimatedNetProfitUsd,
          dynamicPriorityFeeLamports: dynamicFee,
        };
        await saveMonitorState(this.config, this.state);
        this.log(
          `DRY-RUN 触发 ${shortMint(holding.mint)}：最低卖出 ${formatUsd(
            finalEvaluation.minimumSellValueUsd,
          )}，估算净利润 ${formatUsd(
            finalEvaluation.estimatedNetProfitUsd,
          )}；已生成未签名交易，未广播；动态优先费 ${dynamicFee} lamports`,
        );
        this.stop();
        return;
      }

      if (!this.confirm) {
        throw new Error("实盘监控需要 --confirm-auto-sell");
      }
      if (!this.keypair) {
        throw new Error("实盘监控没有可用的本地 keypair");
      }
      const result = await signAndSendJupiterSwap({
        serializedTransaction: built.swapTransaction,
        keypair: this.keypair,
        connection: this.connection,
        lastValidBlockHeight: built.lastValidBlockHeight,
        commitment: this.config.commitment,
      });
      state.status = "sold";
      state.lastTriggerAt = nowIso();
      state.soldSignature = result.signature;
      state.soldAmountRaw = freshHolding.amountRaw.toString();
      state.soldMinimumOutputLamports =
        finalEvaluation.minimumOutputLamports.toString();
      this.state.activeMint = null;
      this.state.activeMode = null;
      await saveMonitorState(this.config, this.state);
      this.log(
        `实盘卖出第 ${attemptNumber} 次尝试已确认：${shortMint(holding.mint)}；签名 ${result.signature}；动态优先费 ${dynamicFee} lamports`,
      );
      this.stop();
    } catch (error) {
      state.lastError = {
        at: nowIso(),
        message: error instanceof Error ? error.message : "未知错误",
      };
      await saveMonitorState(this.config, this.state);
      this.log(
        `卖出第 ${attemptNumber} 次尝试失败：${state.lastError.message}；冷却 ${this.config.monitor.cooldownMs}ms 后继续检测，余额仍存在且利润仍达标时自动重试`,
      );
    } finally {
      state.selling = false;
    }
  }

  async cycle() {
    const now = Date.now();

    for (const error of this.tracker.consumeErrors?.() || []) {
      this.logThrottled(
        "subscription-parse-error",
        `实时 Token 账户更新解析失败：${error}`,
      );
    }

    if (now >= this.nextReconcileAt) {
      this.nextReconcileAt = now + RPC_RECONCILE_INTERVAL_MS;
      try {
        await this.tracker.hydrate();
      } catch (error) {
        this.logThrottled(
          "hydrate-error",
          `RPC 低频补扫钱包 Token 账户失败：${
            error instanceof Error ? error.message : "未知错误"
          }`,
        );
      }
    }

    if (!this.activeMint) {
      if (now < this.nextDiscoveryAt) return;
      this.nextDiscoveryAt =
        now + this.config.monitor.newTokenDetectionIntervalMs;
      this.discoveryChecks += 1;

      const candidate = await this.discoverFirstNewToken();
      if (!candidate) {
        this.log(
          `每秒检测持续中（累计 ${this.discoveryChecks} 次）：当前没有检测到启动后新出现且仍有余额的代币`,
        );
        return;
      }
      this.activeMint = candidate.holding.mint;
      this.activeState = candidate.state;
      this.log(
        `已锁定第一个新币 ${shortMint(this.activeMint)}；后续不再检测新的持仓，只每 ${this.config.monitor.quoteIntervalMs}ms 监控该币价格`,
      );
    }

    const activeHolding = this.tracker.holding(this.activeMint);
    if (!activeHolding || activeHolding.amountRaw <= 0n) {
      this.log(`锁定代币 ${shortMint(this.activeMint)} 已无余额，本次监控结束`);
      if (this.activeState && this.activeState.status !== "sold") {
        this.activeState.status = "balance-zero";
      }
      this.state.activeMint = null;
      this.state.activeMode = null;
      await saveMonitorState(this.config, this.state);
      this.stop();
      return;
    }

    const candidate = {
      holding: activeHolding,
      state: this.activeState,
    };
    const mint = this.activeMint;
    try {
      const evaluation = await this.quoteHolding(candidate);
      candidate.state.lastQuoteAt = nowIso();
      candidate.state.lastMinimumSellValueUsd = evaluation.minimumSellValueUsd;
      candidate.state.lastEstimatedNetProfitUsd = evaluation.estimatedNetProfitUsd;
      this.logThrottled(
        `quote-${mint}`,
        `${shortMint(mint)} 余额 ${candidate.holding.amountRaw.toString()}；最低可执行卖出 ${formatUsd(
          evaluation.minimumSellValueUsd,
        )}；估算净利润 ${formatUsd(
          evaluation.estimatedNetProfitUsd,
        )}；目标 ${formatUsd(this.config.monitor.profitTargetUsd)}`,
      );
      if (
        evaluation.grossProfitUsd >= this.config.monitor.profitTargetUsd
      ) {
        await this.executeSale(candidate, evaluation);
      }
    } catch (error) {
      this.logThrottled(
        `quote-error-${mint}`,
        `${shortMint(mint)} 报价/利润检测失败：${
          error instanceof Error ? error.message : "未知错误"
        }`,
      );
    }
  }

  async run({ once = false } = {}) {
    await this.initialise();
    try {
      do {
        const startedAt = Date.now();
        await this.cycle();
        if (once || this.stopping) break;
        const elapsed = Date.now() - startedAt;
        const interval = this.activeMint
          ? this.config.monitor.quoteIntervalMs
          : this.config.monitor.newTokenDetectionIntervalMs;
        await sleep(Math.max(0, interval - elapsed));
      } while (!this.stopping);
    } finally {
      await this.tracker.close();
      if (this.state) await saveMonitorState(this.config, this.state);
      this.log("监控已正常停止");
      await this.logWriteQueue;
    }
  }

  stop() {
    this.stopping = true;
  }
}

export async function runPumpFunMonitor({
  configPath,
  live = false,
  confirm = false,
  once = false,
}) {
  const config = await loadConfig(configPath);
  if (config.network !== "mainnet-beta") {
    throw new Error("Pump.fun 监控只允许 mainnet-beta");
  }
  if (live && !confirm) {
    throw new Error("实盘监控必须同时提供 --live 和 --confirm-auto-sell");
  }
  if (live && !config.jupiterApiKey) {
    throw new Error(
      "实盘监控必须在 config.local.json 配置 jupiterApiKey，避免报价接口触发 Keyless 限频",
    );
  }

  const { publicKey, keypair } = await resolveWallet(config);
  if (live && !keypair) {
    throw new Error(
      "实盘监控没有本地 keypair；请在 config.local.json 配置 keypairPath 或 privateKeyBase58，不要粘贴到对话中",
    );
  }
  const monitor = new PumpFunMonitor({
    config,
    publicKey,
    keypair: live ? keypair : undefined,
    live,
    confirm,
  });
  const stop = (signal) => {
    monitor.log(`收到 ${signal} 退出信号，正在正常停止`);
    monitor.stop();
  };
  const stopOnSigint = () => stop("SIGINT");
  const stopOnSigterm = () => stop("SIGTERM");
  process.once("SIGINT", stopOnSigint);
  process.once("SIGTERM", stopOnSigterm);
  try {
    await monitor.run({ once });
  } finally {
    process.off("SIGINT", stopOnSigint);
    process.off("SIGTERM", stopOnSigterm);
  }
}
