// Preserve the original failure details before Node terminates the worker.
// Heroku's short log view often shows only the final Pipe.onStreamRead frames.
process.on("uncaughtExceptionMonitor", (error, origin) => {
  const detail = error as NodeJS.ErrnoException;
  console.error("[worker:fatal] uncaught exception", {
    origin,
    name: detail?.name || "Error",
    message: detail?.message || String(error),
    code: detail?.code || null,
    errno: detail?.errno ?? null,
    syscall: detail?.syscall || null,
    address: detail?.address || null,
    port: detail?.port ?? null,
    stack: detail?.stack || null,
  });
});

process.on("unhandledRejection", (reason) => {
  const error = reason instanceof Error ? reason : new Error(String(reason));
  console.error("[worker:fatal] unhandled promise rejection", {
    name: error.name,
    message: error.message,
    stack: error.stack || null,
  });
});

console.log("[worker-bootstrap] Starting Telegram worker", {
  node: process.version,
  platform: process.platform,
  cwd: process.cwd(),
});

import("./telegram.ts")
  .then(() => {
    console.log("[worker-bootstrap] Telegram worker module loaded");
  })
  .catch((error) => {
    console.error("[worker-bootstrap] Telegram worker failed before startup:", error);
    if (error instanceof Error) console.error(error.stack || error.message);
    process.exitCode = 1;
  });
