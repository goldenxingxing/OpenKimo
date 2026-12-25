import i18n from "./i18n";

const DYNAMIC_IMPORT_ERROR_PATTERNS: string[] = [
  "Failed to fetch dynamically imported module",
  "Importing a module script failed",
  "Failed to load module script",
  "ChunkLoadError",
];

/** Shared with bootstrap.tsx so one stale chunk cannot reload twice. */
const DYNAMIC_IMPORT_RELOAD_KEY = "kimo:dynamic-import-reload";

const isDynamicImportFailure = (error: unknown): boolean =>
  error instanceof Error &&
  DYNAMIC_IMPORT_ERROR_PATTERNS.some((pattern) =>
    error.message.includes(pattern),
  );

/**
 * The recovery listeners live in ./bootstrap, which has not run yet when this
 * first import fails, so a stale tab (a hashed chunk removed by a new deploy)
 * gets the same single guarded reload here.
 */
const reloadOnceForStaleChunk = (error: unknown): boolean => {
  if (!isDynamicImportFailure(error)) return false;
  try {
    if (sessionStorage.getItem(DYNAMIC_IMPORT_RELOAD_KEY) === "1") return false;
    sessionStorage.setItem(DYNAMIC_IMPORT_RELOAD_KEY, "1");
  } catch {
    // Storage blocked: rather a visible message than a possible reload loop.
    return false;
  }
  window.location.reload();
  return true;
};

/** Startup failed for good: say so instead of leaving #root blank. */
const showStartupError = (): void => {
  const root = document.getElementById("root");
  if (!root) return;
  root.textContent = i18n.t("errors:unexpected");
};

const bootstrap = async (): Promise<void> => {
  if (import.meta.env.DEV) {
    try {
      const { scan } = await import("react-scan");
      scan({ enabled: true });
    } catch {
      // react-scan not available, skip
    }
  }

  await import("./bootstrap");
};

bootstrap().catch((error: unknown) => {
  console.error("[main] bootstrap failed:", error);
  if (reloadOnceForStaleChunk(error)) return;
  showStartupError();
});
