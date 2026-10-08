import {
  TOKEN_2022_PROGRAM_ID,
  TOKEN_PROGRAM_ID,
} from "@solana/spl-token";
import { PublicKey } from "@solana/web3.js";
import { formatAtomicAmount, atomicAmountToNumber } from "./format.mjs";

export const WRAPPED_SOL_MINT = "So11111111111111111111111111111111111111112";

const RETRY_DELAYS_MS = [250, 750, 1500];

function sleep(milliseconds) {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

async function withRetry(task, attempts = RETRY_DELAYS_MS.length + 1) {
  let lastError;
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    try {
      return await task();
    } catch (error) {
      lastError = error;
      if (attempt < attempts - 1) {
        await sleep(RETRY_DELAYS_MS[attempt] || 1500);
      }
    }
  }
  throw lastError;
}

function mergeToken(existing, account, programName) {
  const parsed = account.account?.data?.parsed;
  const info = parsed?.info;
  const tokenAmount = info?.tokenAmount;
  if (parsed?.type !== "account" || !info?.mint || !tokenAmount) {
    return existing;
  }

  const rawAmount = BigInt(tokenAmount.amount);
  const current = existing || {
    mint: info.mint,
    amountRaw: 0n,
    decimals: tokenAmount.decimals,
    programs: new Set(),
    tokenAccounts: [],
  };

  if (current.decimals !== tokenAmount.decimals) {
    throw new Error(`同一 mint 返回了不一致的 decimals：${info.mint}`);
  }

  current.amountRaw += rawAmount;
  current.programs.add(programName);
  current.tokenAccounts.push({
    address: account.pubkey.toBase58(),
    amountRaw: rawAmount.toString(),
    amount: formatAtomicAmount(rawAmount.toString(), tokenAmount.decimals),
  });
  return current;
}

function normaliseToken(token) {
  return {
    mint: token.mint,
    amountRaw: token.amountRaw.toString(),
    amount: formatAtomicAmount(token.amountRaw.toString(), token.decimals),
    amountNumber: atomicAmountToNumber(token.amountRaw.toString(), token.decimals),
    decimals: token.decimals,
    programs: [...token.programs].sort(),
    tokenAccounts: token.tokenAccounts,
  };
}

async function getTokenAccounts(connection, owner, programId, programName, commitment) {
  const response = await withRetry(() =>
    connection.getParsedTokenAccountsByOwner(
      owner,
      { programId },
      commitment,
    ),
  );
  return {
    slot: response.context?.slot,
    programName,
    accounts: response.value,
  };
}

export async function scanWallet({
  connection,
  publicKey,
  commitment,
  includeZeroBalances = false,
  network,
}) {
  const [nativeLamports, slot, legacyResult, token2022Result] = await Promise.all([
    withRetry(() => connection.getBalance(publicKey, commitment)),
    withRetry(() => connection.getSlot(commitment)),
    getTokenAccounts(
      connection,
      publicKey,
      TOKEN_PROGRAM_ID,
      "spl-token",
      commitment,
    ),
    getTokenAccounts(
      connection,
      publicKey,
      TOKEN_2022_PROGRAM_ID,
      "spl-token-2022",
      commitment,
    ),
  ]);

  const tokenMap = new Map();
  for (const result of [legacyResult, token2022Result]) {
    for (const account of result.accounts) {
      const parsed = account.account?.data?.parsed;
      const rawAmount = parsed?.info?.tokenAmount?.amount;
      if (!includeZeroBalances && rawAmount === "0") continue;
      const merged = mergeToken(
        tokenMap.get(parsed?.info?.mint),
        account,
        result.programName,
      );
      if (merged) tokenMap.set(merged.mint, merged);
    }
  }

  const tokens = [...tokenMap.values()]
    .map(normaliseToken)
    .sort((left, right) => {
      const leftValue = BigInt(left.amountRaw);
      const rightValue = BigInt(right.amountRaw);
      if (leftValue === rightValue) return left.mint.localeCompare(right.mint);
      return leftValue > rightValue ? -1 : 1;
    });

  return {
    walletAddress: publicKey.toBase58(),
    network,
    commitment,
    slot,
    nativeSol: {
      mint: WRAPPED_SOL_MINT,
      amountRaw: String(nativeLamports),
      amount: formatAtomicAmount(String(nativeLamports), 9),
      amountNumber: nativeLamports / 1e9,
      decimals: 9,
    },
    tokens,
    tokenAccountCount: tokens.reduce(
      (total, token) => total + token.tokenAccounts.length,
      0,
    ),
    warnings: [],
  };
}

async function fetchJson(url, headers = {}) {
  return withRetry(async () => {
    const response = await fetch(url, { headers });
    if (!response.ok) return { ok: false, status: response.status };
    return { ok: true, data: await response.json() };
  });
}

function chunks(values, size) {
  const result = [];
  for (let index = 0; index < values.length; index += size) {
    result.push(values.slice(index, index + size));
  }
  return result;
}

export async function enrichWithJupiterPrices(report, apiKey = "") {
  const holdings = [
    report.nativeSol,
    ...report.tokens,
  ];
  const mints = [...new Set(holdings.map((holding) => holding.mint))];
  const headers = apiKey ? { "x-api-key": apiKey } : {};
  const prices = new Map();
  const warnings = [];

  for (const batch of chunks(mints, 50)) {
    const url = `https://api.jup.ag/price/v3?ids=${encodeURIComponent(batch.join(","))}`;
    try {
      const result = await fetchJson(url, headers);
      if (!result.ok) {
        warnings.push(`Jupiter Price API 返回 HTTP ${result.status}，已跳过估值`);
        continue;
      }
      for (const [mint, price] of Object.entries(result.data || {})) {
        const usdPrice = Number(price?.usdPrice);
        if (!Number.isFinite(usdPrice)) continue;
        prices.set(mint, {
          usdPrice,
          priceBlockId: price?.blockId,
          priceChange24h: price?.priceChange24h,
        });
      }
    } catch {
      warnings.push("无法访问 Jupiter Price API，已跳过估值");
    }
  }

  let totalUsdValue = 0;
  let pricedHoldingCount = 0;
  for (const holding of holdings) {
    const price = prices.get(holding.mint);
    if (!price) continue;
    holding.jupiterUsdPrice = price.usdPrice;
    holding.usdPrice = price.usdPrice;
    holding.usdValue = holding.amountNumber * price.usdPrice;
    holding.priceSource = "Jupiter";
    holding.priceBlockId = price.priceBlockId;
    holding.priceChange24h = price.priceChange24h;
    totalUsdValue += holding.usdValue;
    pricedHoldingCount += 1;
  }

  report.totalUsdValue = pricedHoldingCount > 0 ? totalUsdValue : undefined;
  report.pricedHoldingCount = pricedHoldingCount;
  report.warnings.push(...warnings);
  return report;
}

export async function enrichWithJupiterTokenInfo(report, apiKey = "") {
  const mints = report.tokens.map((token) => token.mint);
  if (mints.length === 0) return report;

  const headers = apiKey ? { "x-api-key": apiKey } : {};
  const url = `https://api.jup.ag/tokens/v2/search?query=${encodeURIComponent(
    mints.join(","),
  )}`;

  try {
    const result = await fetchJson(url, headers);
    if (!result.ok) {
      report.warnings.push(
        `Jupiter Tokens API 返回 HTTP ${result.status}，已跳过名称和市场信息`,
      );
      return report;
    }

    const infoByMint = new Map(
      (Array.isArray(result.data) ? result.data : []).map((item) => [item.id, item]),
    );
    for (const token of report.tokens) {
      const info = infoByMint.get(token.mint);
      if (!info) continue;
      token.name = info.name;
      token.symbol = info.symbol;
      token.icon = info.icon || undefined;
      token.launchpad = info.launchpad;
      token.isVerified = info.isVerified;
      token.holderCount = info.holderCount;
      token.liquidityUsd = info.liquidity;
      token.marketCapUsd = info.mcap;
      token.fdvUsd = info.fdv;
      token.organicScore = info.organicScore;
      token.organicScoreLabel = info.organicScoreLabel;
      token.createdAt = info.createdAt;
      token.graduatedAt = info.graduatedAt;
      token.firstPool = info.firstPool;
      token.tags = info.tags;
      token.audit = info.audit;

      if (token.usdPrice === undefined && Number.isFinite(Number(info.usdPrice))) {
        token.usdPrice = Number(info.usdPrice);
        token.usdValue = token.amountNumber * token.usdPrice;
        token.priceBlockId = info.priceBlockId;
        token.priceChange24h = info.stats24h?.priceChange;
      }
    }
  } catch {
    report.warnings.push("无法访问 Jupiter Tokens API，已跳过名称和市场信息");
  }
  return report;
}

function recalculateUsdTotal(report) {
  const holdings = [report.nativeSol, ...report.tokens];
  let totalUsdValue = 0;
  let pricedHoldingCount = 0;
  for (const holding of holdings) {
    if (holding.usdValue === undefined) continue;
    totalUsdValue += holding.usdValue;
    pricedHoldingCount += 1;
  }
  report.totalUsdValue = pricedHoldingCount > 0 ? totalUsdValue : undefined;
  report.pricedHoldingCount = pricedHoldingCount;
  return report;
}

export async function enrichWithPumpFunPrices(report, preferred = true) {
  if (report.tokens.length === 0) return report;

  for (const token of report.tokens) {
    try {
      const url = `https://frontend-api-v3.pump.fun/coins/${token.mint}`;
      const result = await fetchJson(url);
      if (!result.ok || !result.data) continue;

      const data = result.data;
      const baseDecimals = Number(data.base_decimals ?? token.decimals);
      const totalSupplyRaw = Number(data.total_supply);
      const humanSupply = totalSupplyRaw / 10 ** baseDecimals;
      const marketCapUsd = Number(data.usd_market_cap ?? data.market_cap_usd);
      let pumpFunPrice =
        Number.isFinite(marketCapUsd) && humanSupply > 0
          ? marketCapUsd / humanSupply
          : undefined;

      if (!Number.isFinite(pumpFunPrice)) {
        const virtualSol = Number(data.virtual_sol_reserves) / 1e9;
        const virtualTokens =
          Number(data.virtual_token_reserves) / 10 ** baseDecimals;
        const solPrice = report.nativeSol.usdPrice;
        if (virtualSol > 0 && virtualTokens > 0 && Number.isFinite(solPrice)) {
          pumpFunPrice = (virtualSol / virtualTokens) * solPrice;
        }
      }

      if (!Number.isFinite(pumpFunPrice)) continue;
      token.pumpfunUsdPrice = pumpFunPrice;
      token.pumpfun = {
        marketCapUsd: data.usd_market_cap ?? data.market_cap_usd,
        marketCapSol: data.market_cap_quote,
        lastTradeTimestamp: data.last_trade_timestamp,
        complete: data.complete,
        bondingCurve: data.bonding_curve,
        virtualSolReserves: data.virtual_sol_reserves,
        virtualTokenReserves: data.virtual_token_reserves,
        updatedAt: data.updated_at,
      };
      if (preferred) {
        token.usdPrice = pumpFunPrice;
        token.usdValue = token.amountNumber * pumpFunPrice;
        token.priceSource = "pump.fun";
      }
    } catch {
      report.warnings.push(`无法读取 ${token.mint} 的 Pump.fun 价格`);
    }
  }

  return preferred ? recalculateUsdTotal(report) : report;
}

const BINANCE_WEB3_DYNAMIC_URL =
  "https://web3.binance.com/bapi/defi/v4/public/wallet-direct/buw/wallet/market/token/dynamic/info/ai";

function numberOrUndefined(value) {
  const number = Number(value);
  return Number.isFinite(number) ? number : undefined;
}

function mapBinanceDynamicData(data) {
  return {
    price: data.price,
    aggPrice: data.aggPrice,
    nativeTokenPrice: data.nativeTokenPrice,
    percentChange24h: data.percentChange24h,
    volume24h: data.volume24h,
    volume24hBuy: data.volume24hBuy,
    volume24hSell: data.volume24hSell,
    count24h: data.count24h,
    marketCap: data.marketCap,
    totalSupply: data.totalSupply,
    circulatingSupply: data.circulatingSupply,
    priceHigh24h: data.priceHigh24h,
    priceLow24h: data.priceLow24h,
    liquidity: data.liquidity,
    holders: data.holders,
    launchTime: data.launchTime,
    binanceDexSwitch: data.binanceDexSwitch,
  };
}

export async function enrichWithBinancePrices(report, preferred = true) {
  const holdings = [report.nativeSol, ...report.tokens];

  for (const holding of holdings) {
    try {
      const url = `${BINANCE_WEB3_DYNAMIC_URL}?chainId=CT_501&contractAddress=${encodeURIComponent(
        holding.mint,
      )}`;
      const result = await fetchJson(url, {
        "Accept-Encoding": "identity",
        "User-Agent": "limefinance-pump-sol/1.0",
      });
      if (!result.ok) {
        report.warnings.push(
          `Binance Web3 动态行情返回 HTTP ${result.status}，已跳过 ${holding.mint}`,
        );
        continue;
      }

      const envelope = result.data;
      const data = envelope?.code === "000000" ? envelope.data : undefined;
      if (!data) {
        report.warnings.push(
          `Binance Web3 动态行情未返回 ${holding.mint} 的有效数据`,
        );
        continue;
      }

      const binanceUsdPrice = numberOrUndefined(data.price);
      if (binanceUsdPrice === undefined) continue;

      holding.binanceUsdPrice = binanceUsdPrice;
      holding.binance = mapBinanceDynamicData(data);
      if (preferred) {
        holding.usdPrice = binanceUsdPrice;
        holding.usdValue = holding.amountNumber * binanceUsdPrice;
        holding.priceSource = "Binance Web3";
        holding.priceChange24h = data.percentChange24h;
      }
    } catch {
      report.warnings.push(
        `无法读取 ${holding.mint} 的 Binance Web3 价格`,
      );
    }
  }

  return preferred ? recalculateUsdTotal(report) : report;
}

function accountKeyToString(accountKey) {
  if (typeof accountKey === "string") return accountKey;
  if (accountKey?.pubkey?.toBase58) return accountKey.pubkey.toBase58();
  return accountKey?.pubkey || "";
}

function amountFromBalances(balances, accountIndex, mint) {
  const balance = (balances || []).find(
    (item) => item.accountIndex === accountIndex && item.mint === mint,
  );
  return BigInt(balance?.uiTokenAmount?.amount || "0");
}

function collectInstructions(transaction) {
  const instructions = [
    ...(transaction?.transaction?.message?.instructions || []),
  ];
  for (const group of transaction?.meta?.innerInstructions || []) {
    instructions.push(...(group.instructions || []));
  }
  return instructions;
}

function findTransferDetails(transaction, mint, tokenAccount) {
  for (const instruction of collectInstructions(transaction)) {
    const parsed = instruction?.parsed;
    const info = parsed?.info;
    if (!info || !/transfer/i.test(parsed?.type || "") || info.mint !== mint) {
      continue;
    }
    if (info.destination === tokenAccount || info.source === tokenAccount) {
      return { source: info.source, destination: info.destination };
    }
  }
  return {};
}

function transactionHasSwapEvidence(transaction) {
  const text = [
    ...(transaction?.meta?.logMessages || []),
    ...collectInstructions(transaction).flatMap((instruction) => [
      instruction?.program || "",
      instruction?.programId || "",
      instruction?.parsed?.type || "",
    ]),
  ]
    .join(" ")
    .toLowerCase();
  return /swap|jupiter|raydium|pump.?swap|meteora|orca/.test(text);
}

function transactionFeePayer(transaction) {
  return accountKeyToString(
    transaction?.transaction?.message?.accountKeys?.[0],
  );
}

function userLamportDelta(transaction, walletAddress) {
  const keys = transaction?.transaction?.message?.accountKeys || [];
  const index = keys.findIndex((key) => accountKeyToString(key) === walletAddress);
  if (index < 0) return undefined;
  const before = transaction?.meta?.preBalances?.[index];
  const after = transaction?.meta?.postBalances?.[index];
  if (before === undefined || after === undefined) return undefined;
  return Number(after) - Number(before);
}

function isoTimes(blockTime) {
  if (blockTime === null || blockTime === undefined) {
    return { timeUtc: null, timeShanghai: null };
  }
  const date = new Date(Number(blockTime) * 1000);
  const timeShanghai = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  })
    .format(date)
    .replace(/\//g, "-");
  return { timeUtc: date.toISOString(), timeShanghai };
}

function makeActivity({
  transaction,
  signatureInfo,
  token,
  tokenAccount,
  walletAddress,
}) {
  if (!transaction || transaction.meta?.err) return null;
  const keys = transaction.transaction?.message?.accountKeys || [];
  const accountIndex = keys.findIndex(
    (key) => accountKeyToString(key) === tokenAccount.address,
  );
  if (accountIndex < 0) return null;

  const before = amountFromBalances(
    transaction.meta?.preTokenBalances,
    accountIndex,
    token.mint,
  );
  const after = amountFromBalances(
    transaction.meta?.postTokenBalances,
    accountIndex,
    token.mint,
  );
  const delta = after - before;
  if (delta === 0n) return null;

  const transfer = findTransferDetails(transaction, token.mint, tokenAccount.address);
  const swapEvidence = transactionHasSwapEvidence(transaction);
  const direction = delta > 0n ? "in" : "out";
  const time = isoTimes(transaction.blockTime ?? signatureInfo.blockTime);
  const accountCreated = (transaction.transaction?.message?.instructions || []).some(
    (instruction) =>
      instruction.program === "spl-associated-token-account" &&
      instruction.parsed?.type === "create" &&
      instruction.parsed?.info?.account === tokenAccount.address,
  );

  return {
    signature: signatureInfo.signature,
    slot: transaction.slot,
    blockTime: transaction.blockTime ?? signatureInfo.blockTime,
    ...time,
    direction,
    deltaRaw: delta.toString(),
    delta: formatAtomicAmount(delta.toString(), token.decimals),
    kind: swapEvidence
      ? "swap_or_trade_evidence"
      : transfer.source || transfer.destination
        ? "token_transfer"
        : "balance_change",
    source: transfer.source,
    destination: transfer.destination,
    feePayer: transactionFeePayer(transaction),
    walletWasFeePayer: transactionFeePayer(transaction) === walletAddress,
    walletLamportDelta: userLamportDelta(transaction, walletAddress),
    accountCreated,
  };
}

function sortActivities(activities) {
  return activities.sort((left, right) => {
    const leftTime = left.blockTime ?? 0;
    const rightTime = right.blockTime ?? 0;
    return leftTime - rightTime || left.slot - right.slot;
  });
}

export async function enrichWithHistory(
  report,
  { connection, commitment, limit = 100, eventsLimit = 20 },
) {
  for (const token of report.tokens) {
    const allActivities = [];
    let signaturesScanned = 0;
    let truncated = false;

    for (const tokenAccount of token.tokenAccounts) {
      let signatures;
      try {
        signatures = await withRetry(() =>
          connection.getSignaturesForAddress(
            new PublicKey(tokenAccount.address),
            { limit },
            commitment,
          ),
        );
      } catch {
        report.warnings.push(`无法读取 ${token.mint} 的历史签名`);
        continue;
      }

      signaturesScanned += signatures.length;
      truncated ||= signatures.length >= limit;
      for (const signatureInfo of signatures) {
        try {
          const transaction = await withRetry(() =>
            connection.getParsedTransaction(signatureInfo.signature, {
              commitment,
              maxSupportedTransactionVersion: 0,
            }),
          );
          const activity = makeActivity({
            transaction,
            signatureInfo,
            token,
            tokenAccount,
            walletAddress: report.walletAddress,
          });
          if (activity) allActivities.push(activity);
        } catch {
          report.warnings.push(`无法解析 ${token.mint} 的一笔历史交易`);
        }
      }
    }

    const activities = sortActivities(allActivities);
    const received = activities.filter((activity) => activity.direction === "in");
    token.history = {
      signaturesScanned,
      truncated,
      firstActivity: activities[0],
      firstReceived: received[0],
      lastActivity: activities[activities.length - 1],
      lastReceived: received[received.length - 1],
      events: activities.slice(-eventsLimit),
    };
  }
  return report;
}
