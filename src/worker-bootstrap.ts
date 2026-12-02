import { writeSync } from "node:fs";

function writeFatal(label: string, error: unknown, extra: Record<string, unknown> = {}) {
  const detail = error instanceof Error ? error as NodeJS.ErrnoException : new Error(String(error));
  const payload = {
    label,
    ...extra,
    name: detail.name || "Error",
    message: detail.message || String(error),
    code: detail.code || null,
    errno: detail.errno ?? null,
    syscall: detail.syscall || null,
    address: detail.address || null,
    port: detail.port ?? null,
    stack: detail.stack || null,
  };
  // Synchronous write is intentional: Heroku's stdout/stderr are pipes and an
  // immediate fatal exit can otherwise truncate pending console output.
  try { writeSync(2, "[worker:fatal] " + JSON.stringify(payload) + "\n"); }
  catch { /* preserve the original process failure */ }
}

console.log("[worker-bootstrap] Starting Telegram worker", {
  node: process.version,
  platform: process.platform,
  cwd: process.cwd(),
});

process.on("uncaughtExceptionMonitor", (error, origin) => {
  writeFatal("uncaught exception", error, { origin });
});
process.on("unhandledRejection", (reason) => {
  writeFatal("unhandled promise rejection", reason);
});
process.on("exit", (code) => {
  try { writeSync(2, "[worker-bootstrap] Process exiting with code " + code + "\n"); }
  catch { /* process is already exiting */ }
});

import("./telegram.ts")
  .then(() => {
    console.log("[worker-bootstrap] Telegram worker module loaded");
  })
  .catch((error) => {
    writeFatal("Telegram worker failed before startup", error);
    process.exitCode = 1;
  });
