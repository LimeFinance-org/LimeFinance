import fs from "node:fs/promises";
import path from "node:path";
import bs58 from "bs58";
import { Keypair, PublicKey } from "@solana/web3.js";

function secretKeyFromValue(value) {
  if (Array.isArray(value)) {
    return Uint8Array.from(value);
  }

  if (typeof value !== "string" || value.trim() === "") {
    throw new Error("私钥配置为空");
  }

  const trimmed = value.trim();
  if (trimmed.startsWith("[")) {
    try {
      const parsed = JSON.parse(trimmed);
      if (!Array.isArray(parsed)) throw new Error("not an array");
      return Uint8Array.from(parsed);
    } catch {
      throw new Error("私钥数组格式无效");
    }
  }

  try {
    return bs58.decode(trimmed);
  } catch {
    throw new Error("Base58 私钥格式无效");
  }
}

function keypairFromSecret(value) {
  try {
    const secretKey = secretKeyFromValue(value);
    if (secretKey.length !== 64) {
      throw new Error("secret key length must be 64 bytes");
    }
    return Keypair.fromSecretKey(secretKey);
  } catch (error) {
    if (error instanceof Error && error.message.includes("私钥")) {
      throw error;
    }
    throw new Error("私钥无法解析；请使用 Solana CLI 64 字节 JSON 数组或 Base58 私钥");
  }
}

async function loadKeypairFromFile(keypairPath, configPath) {
  const resolvedPath = path.resolve(path.dirname(configPath), keypairPath);
  let raw;
  try {
    raw = await fs.readFile(resolvedPath, "utf8");
  } catch {
    throw new Error("无法读取本地 keypair 文件");
  }

  try {
    return keypairFromSecret(JSON.parse(raw));
  } catch (error) {
    if (error instanceof Error && error.message.includes("私钥")) {
      throw error;
    }
    throw new Error("本地 keypair 文件必须是 Solana CLI 的 JSON 数组");
  }
}

export async function resolveWallet(config) {
  let configuredPublicKey = null;
  if (typeof config.walletAddress === "string" && config.walletAddress.trim()) {
    try {
      configuredPublicKey = new PublicKey(config.walletAddress.trim());
    } catch {
      throw new Error("walletAddress 不是有效的 Solana 公钥");
    }
  }

  let keypair = null;
  if (typeof config.keypairPath === "string" && config.keypairPath.trim()) {
    keypair = await loadKeypairFromFile(config.keypairPath.trim(), config.configPath);
  } else if (
    typeof config.privateKeyBase58 === "string" &&
    config.privateKeyBase58.trim()
  ) {
    keypair = keypairFromSecret(config.privateKeyBase58);
  }

  if (configuredPublicKey && keypair && !configuredPublicKey.equals(keypair.publicKey)) {
    throw new Error("walletAddress 与私钥推导出的钱包地址不一致，已停止扫描");
  }

  const publicKey = configuredPublicKey || keypair?.publicKey;
  if (!publicKey) {
    throw new Error(
      "请在 config.local.json 中填写 walletAddress，或配置 keypairPath/privateKeyBase58",
    );
  }

  return { publicKey, keypair };
}
