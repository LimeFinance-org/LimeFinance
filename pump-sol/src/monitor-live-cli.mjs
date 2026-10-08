import syncFs from "node:fs";
import fs from "node:fs/promises";
import path from "node:path";
import { runPumpFunMonitor } from "./monitor.mjs";

function executableDirectory() {
  return process.pkg && process.execPath
    ? path.dirname(process.execPath)
    : process.cwd();
}

async function writeStartupError(error) {
  const message = error instanceof Error ? error.message : "未知错误";
  const details =
    error instanceof Error ? error.stack || error.message : String(error);
  const logPath = path.join(
    executableDirectory(),
    "monitor-startup-error.log",
  );
  const crashLogPath = path.join(executableDirectory(), "monitor-crash.log");
  const timestamp = new Date().toISOString();
  const line = `[${timestamp}] ${message}\n`;
  try {
    await Promise.all([
      fs.appendFile(logPath, line, "utf8"),
      fs.appendFile(
        crashLogPath,
        `[${timestamp}] main rejection\n${details}\n`,
        "utf8",
      ),
    ]);
  } catch {
    // The console output below is still useful if the directory is read-only.
  }
  console.error(`实盘监控失败：${message}`);
  console.error(`详细错误已写入：${crashLogPath}`);
}

let handlingFatalError = false;

function handleFatalError(kind, error) {
  if (handlingFatalError) return;
  handlingFatalError = true;
  const details =
    error instanceof Error ? error.stack || error.message : String(error);
  const logPath = path.join(executableDirectory(), "monitor-crash.log");
  try {
    syncFs.appendFileSync(
      logPath,
      `[${new Date().toISOString()}] ${kind}\n${details}\n`,
      "utf8",
    );
  } catch {
    // Keep the console output if the directory is read-only.
  }
  console.error(`程序发生致命错误（${kind}）：${details}`);
  console.error(`详细错误已写入：${logPath}`);
  process.exit(1);
}

process.on("uncaughtException", (error) => {
  handleFatalError("uncaughtException", error);
});

process.on("unhandledRejection", (reason) => {
  handleFatalError("unhandledRejection", reason);
});

function parseArgs(argv) {
  const options = {
    live: true,
    confirm: true,
    once: false,
  };
  for (let index = 0; index < argv.length; index += 1) {
    const argument = argv[index];
    if (argument === "--once") options.once = true;
    else if (argument === "--config") {
      options.configPath = argv[++index];
      if (!options.configPath) throw new Error("--config 后需要配置文件路径");
    } else if (argument === "--help" || argument === "-h") {
      console.log(
        "双击本程序会直接启动实盘自动卖出；也可以使用 --once 或 --config <path>",
      );
      process.exitCode = 0;
      return null;
    } else {
      throw new Error(`未知参数：${argument}`);
    }
  }
  return options;
}

async function main() {
  const options = parseArgs(process.argv.slice(2));
  if (!options) return;
  await runPumpFunMonitor(options);
}

main().catch((error) => {
  writeStartupError(error).finally(() => {
    process.exitCode = 1;
  });
});
