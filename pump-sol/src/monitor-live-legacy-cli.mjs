import fs from "node:fs";
import path from "node:path";
import { fetch as undiciFetch } from "undici";

// Node 16 (used for Windows Server 2012 compatibility) does not provide the
// browser-compatible global fetch that the monitor uses for API requests.
if (!globalThis.fetch) {
  globalThis.fetch = undiciFetch;
}

import("./monitor-live-cli.mjs").catch((error) => {
  const details =
    error instanceof Error ? error.stack || error.message : String(error);
  const baseDirectory =
    process.pkg && process.execPath
      ? path.dirname(process.execPath)
      : process.cwd();
  try {
    fs.appendFileSync(
      path.join(baseDirectory, "monitor-crash.log"),
      `[${new Date().toISOString()}] legacy bootstrap rejection\n${details}\n`,
      "utf8",
    );
  } catch {
    // The console still shows the bootstrap error.
  }
  console.error(error);
  process.exitCode = 1;
});
