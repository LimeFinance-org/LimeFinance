import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { AccountLayout, TOKEN_PROGRAM_ID } from "@solana/spl-token";
import { Connection, Keypair, PublicKey } from "@solana/web3.js";
import { PumpFunMonitor, WalletTokenTracker } from "../src/monitor.mjs";

function tokenAccountInfo({ mint, owner, amount = "1", decimals = 6 }) {
  return {
    data: {
      parsed: {
        type: "account",
        info: {
          mint,
          owner,
          tokenAmount: { amount, decimals },
        },
      },
    },
  };
}

function rawTokenAccountInfo({ mint, owner, amount = 1n }) {
  const data = Buffer.alloc(AccountLayout.span);
  AccountLayout.encode(
    {
      mint,
      owner,
      amount,
      delegateOption: 0,
      delegate: PublicKey.default,
      state: 1,
      isNativeOption: 0,
      isNative: 0n,
      delegatedAmount: 0n,
      closeAuthorityOption: 0,
      closeAuthority: PublicKey.default,
    },
    data,
  );
  return {
    data,
    executable: false,
    lamports: 2_039_280,
    owner: TOKEN_PROGRAM_ID,
    rentEpoch: 0,
  };
}

test("program subscriptions use raw account data and decode new balances", () => {
  const owner = Keypair.generate().publicKey;
  const mint = Keypair.generate().publicKey;
  const tokenAccount = Keypair.generate().publicKey;
  const callbacks = [];
  const configs = [];
  const connection = {
    onProgramAccountChange(_programId, callback, config) {
      callbacks.push(callback);
      configs.push(config);
      return callbacks.length;
    },
  };
  const tracker = new WalletTokenTracker({
    connection,
    owner,
    commitment: "confirmed",
  });

  assert.equal(tracker.subscribe(), 2);
  assert.equal(configs[0].encoding, undefined);
  assert.equal(configs[1].encoding, undefined);
  callbacks[0](
    {
      accountId: tokenAccount,
      accountInfo: rawTokenAccountInfo({
        mint,
        owner,
        amount: 123n,
      }),
    },
    { slot: 1 },
  );

  assert.equal(tracker.holding(mint.toBase58()).amountRaw, 123n);
  assert.deepEqual(tracker.consumeErrors(), []);

  assert.doesNotThrow(() => callbacks[0]({ accountId: null }));
  assert.match(tracker.consumeErrors()[0], /通知格式不完整/);
});

test("raw program notification passes the web3.js internal validator", () => {
  const owner = Keypair.generate().publicKey;
  const mint = Keypair.generate().publicKey;
  const tokenAccount = Keypair.generate().publicKey;
  const accountInfo = rawTokenAccountInfo({ mint, owner, amount: 123n });
  const connection = new Connection("http://127.0.0.1:8899", "confirmed");

  assert.doesNotThrow(() => {
    connection._wsOnProgramAccountNotification({
      subscription: 99,
      result: {
        context: { slot: 1 },
        value: {
          pubkey: tokenAccount.toBase58(),
          account: {
            executable: accountInfo.executable,
            owner: accountInfo.owner.toBase58(),
            lamports: accountInfo.lamports,
            data: [accountInfo.data.toString("base64"), "base64"],
            rentEpoch: accountInfo.rentEpoch,
          },
        },
      },
    });
  });
});

test("startup hydration queries token programs sequentially", async () => {
  const owner = Keypair.generate().publicKey;
  let active = 0;
  let maximumActive = 0;
  const connection = {
    async getParsedTokenAccountsByOwner() {
      active += 1;
      maximumActive = Math.max(maximumActive, active);
      await new Promise((resolve) => setTimeout(resolve, 5));
      active -= 1;
      return { value: [] };
    },
  };
  const tracker = new WalletTokenTracker({
    connection,
    owner,
    commitment: "confirmed",
  });

  await tracker.hydrate();
  assert.equal(maximumActive, 1);
});

test("one-second discovery checks subscription cache without RPC hydration", async () => {
  const publicKey = Keypair.generate().publicKey;
  const monitor = new PumpFunMonitor({
    config: {
      configPath: "C:/tmp/config.local.json",
      rpcUrl: "http://127.0.0.1:8899",
      commitment: "confirmed",
      monitor: {
        newTokenDetectionIntervalMs: 1_000,
        quoteIntervalMs: 200,
        profitTargetUsd: 30,
        logPath: "monitor.log",
        statePath: "monitor-state.json",
      },
      trade: {},
    },
    publicKey,
  });
  let hydrateCalls = 0;
  monitor.tracker = {
    holdings: () => [],
    hydrate: async () => {
      hydrateCalls += 1;
    },
  };
  monitor.state = { tokens: {} };
  monitor.subscriptionCount = 2;
  const messages = [];
  monitor.log = (message) => messages.push(message);

  await monitor.cycle();
  monitor.nextDiscoveryAt = 0;
  await monitor.cycle();

  assert.equal(monitor.discoveryChecks, 2);
  assert.equal(hydrateCalls, 0);
  assert.deepEqual(messages, [
    "每秒检测持续中（累计 1 次）：当前没有检测到启动后新出现且仍有余额的代币",
    "每秒检测持续中（累计 2 次）：当前没有检测到启动后新出现且仍有余额的代币",
  ]);

  monitor.nextDiscoveryAt = 0;
  monitor.nextReconcileAt = 0;
  await monitor.cycle();
  assert.equal(hydrateCalls, 1);
});

test("live restart resumes a persisted unsold target", async (context) => {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "lime-monitor-"));
  context.after(() => fs.rm(directory, { recursive: true, force: true }));

  const publicKey = Keypair.generate().publicKey;
  const mint = Keypair.generate().publicKey.toBase58();
  const statePath = path.join(directory, "monitor-state.json");
  await fs.writeFile(
    statePath,
    JSON.stringify({
      version: 2,
      activeMint: mint,
      activeMode: "live",
      tokens: {
        [mint]: {
          mint,
          status: "watching",
          selling: true,
          initialPurchaseCostUsd: 0,
        },
      },
    }),
  );

  const holding = {
    mint,
    decimals: 6,
    amountRaw: 123n,
    tokenAccounts: [],
  };
  const monitor = new PumpFunMonitor({
    config: {
      configPath: path.join(directory, "config.local.json"),
      rpcUrl: "http://127.0.0.1:8899",
      commitment: "confirmed",
      monitor: {
        newTokenDetectionIntervalMs: 1_000,
        quoteIntervalMs: 1_200,
        profitTargetUsd: 30,
        issuanceCostBudgetUsd: 8,
        cooldownMs: 1_000,
        logPath: "monitor.log",
        statePath: "monitor-state.json",
      },
      trade: {
        slippageBps: 2_000,
        priorityLevel: "veryHigh",
        maxPriorityFeeLamports: 10_000_000,
      },
    },
    publicKey,
    live: true,
    confirm: true,
  });
  monitor.tracker = {
    hydrate: async () => [holding],
    holdings: () => [holding],
    subscribe: () => 2,
  };
  const messages = [];
  monitor.log = (message) => messages.push(message);

  await monitor.initialise();

  assert.equal(monitor.activeMint, mint);
  assert.equal(monitor.activeState.selling, false);
  assert.ok(messages.some((message) => message.includes("恢复未完成目标")));
});
