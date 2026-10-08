import { PublicKey, VersionedTransaction } from "@solana/web3.js";

export const SOL_MINT = "So11111111111111111111111111111111111111112";
export const JUPITER_QUOTE_URL = "https://api.jup.ag/swap/v1/quote";
export const JUPITER_SWAP_URL = "https://api.jup.ag/swap/v1/swap";

function headers(apiKey) {
  return {
    Accept: "application/json",
    "Content-Type": "application/json",
    "User-Agent": "limefinance-pump-sol/1.0",
    ...(apiKey ? { "x-api-key": apiKey } : {}),
  };
}

async function requestJson(url, options = {}) {
  const response = await fetch(url, options);
  let data;
  try {
    data = await response.json();
  } catch {
    throw new Error(`交易接口返回了无法解析的响应（HTTP ${response.status}）`);
  }
  if (!response.ok) {
    const detail = data?.error || data?.message || `HTTP ${response.status}`;
    throw new Error(`交易接口请求失败：${detail}`);
  }
  if (data?.error) throw new Error(`交易接口返回错误：${data.error}`);
  return data;
}

function validateAmountRaw(amountRaw) {
  if (!/^\d+$/.test(String(amountRaw))) {
    throw new Error("amountRaw 必须是非负整数（最小单位数量）");
  }
  if (BigInt(amountRaw) <= 0n) throw new Error("amountRaw 必须大于 0");
  return String(amountRaw);
}

function validateSlippageBps(slippageBps) {
  const value = Number(slippageBps);
  if (!Number.isInteger(value) || value < 0 || value > 5000) {
    throw new Error("slippageBps 必须是 0 到 5000 之间的整数");
  }
  return value;
}

export async function getJupiterQuote({
  inputMint,
  outputMint,
  amountRaw,
  slippageBps = 100,
  apiKey = "",
}) {
  if (!inputMint || !outputMint) {
    throw new Error("inputMint 和 outputMint 都不能为空");
  }
  const amount = validateAmountRaw(amountRaw);
  const slippage = validateSlippageBps(slippageBps);
  const url = new URL(JUPITER_QUOTE_URL);
  url.searchParams.set("inputMint", inputMint);
  url.searchParams.set("outputMint", outputMint);
  url.searchParams.set("amount", amount);
  url.searchParams.set("slippageBps", String(slippage));
  url.searchParams.set("restrictIntermediateTokens", "true");
  return requestJson(url, { headers: headers(apiKey) });
}

export async function buildUnsignedJupiterSwap({
  quoteResponse,
  userPublicKey,
  apiKey = "",
  priorityLevel = "veryHigh",
  maxPriorityFeeLamports = 10_000_000,
}) {
  if (!quoteResponse || typeof quoteResponse !== "object") {
    throw new Error("quoteResponse 无效");
  }
  let publicKey;
  try {
    publicKey = new PublicKey(userPublicKey).toBase58();
  } catch {
    throw new Error("userPublicKey 不是有效的 Solana 地址");
  }
  const maxFee = Number(maxPriorityFeeLamports);
  if (!Number.isInteger(maxFee) || maxFee < 0 || maxFee > 10_000_000) {
    throw new Error("maxPriorityFeeLamports 必须是 0 到 10000000 之间的整数");
  }
  if (!new Set(["medium", "high", "veryHigh"]).has(priorityLevel)) {
    throw new Error("priorityLevel 只能是 medium、high 或 veryHigh");
  }

  return requestJson(JUPITER_SWAP_URL, {
    method: "POST",
    headers: headers(apiKey),
    body: JSON.stringify({
      quoteResponse,
      userPublicKey: publicKey,
      wrapAndUnwrapSol: true,
      dynamicComputeUnitLimit: true,
      prioritizationFeeLamports: {
        priorityLevelWithMaxLamports: {
          priorityLevel,
          maxLamports: maxFee,
        },
      },
    }),
  });
}

export function inspectUnsignedTransaction(serializedTransaction) {
  if (typeof serializedTransaction !== "string" || !serializedTransaction) {
    throw new Error("接口没有返回 serialized transaction");
  }
  const bytes = Buffer.from(serializedTransaction, "base64");
  if (bytes.length === 0) throw new Error("serialized transaction 为空");

  try {
    const transaction = VersionedTransaction.deserialize(bytes);
    return {
      serializedBytes: bytes.length,
      transactionType: "versioned",
      signatureSlots: transaction.signatures.length,
      instructionCount: transaction.message.compiledInstructions.length,
      recentBlockhash: transaction.message.recentBlockhash,
    };
  } catch {
    return {
      serializedBytes: bytes.length,
      transactionType: "unparsed",
    };
  }
}

export async function signAndSendJupiterSwap({
  serializedTransaction,
  keypair,
  connection,
  lastValidBlockHeight,
  commitment = "confirmed",
}) {
  if (!keypair) throw new Error("没有可用的本地 keypair，拒绝签名");
  if (!connection) throw new Error("缺少 Solana RPC connection");

  const transaction = VersionedTransaction.deserialize(
    Buffer.from(serializedTransaction, "base64"),
  );
  transaction.sign([keypair]);
  const signature = await connection.sendRawTransaction(transaction.serialize(), {
    skipPreflight: false,
    maxRetries: 2,
  });
  const confirmation = await connection.confirmTransaction(
    {
      signature,
      blockhash: transaction.message.recentBlockhash,
      lastValidBlockHeight,
    },
    commitment,
  );
  if (confirmation.value?.err) {
    throw new Error(`交易已广播但链上执行失败：${JSON.stringify(confirmation.value.err)}`);
  }
  return { signature, confirmation };
}
