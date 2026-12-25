import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "./index.css";
import "./i18n";
import App from "./App.tsx";
import { ErrorBoundary } from "./components/error-boundary";
import { installSessionExpiryInterceptor } from "./lib/session-expiry";
import { PluginSystemProvider } from "./plugins";

const DYNAMIC_IMPORT_ERROR_PATTERNS: string[] = [
  "Failed to fetch dynamically imported module",
  "Importing a module script failed",
  "Failed to load module script",
  "ChunkLoadError",
];

const isDynamicImportFailure = (error: Error): boolean =>
  DYNAMIC_IMPORT_ERROR_PATTERNS.some((pattern) =>
    error.message.includes(pattern),
  );

const DYNAMIC_IMPORT_RELOAD_KEY = "kimo:dynamic-import-reload";

const shouldReloadAfterDynamicImportFailure = (): boolean => {
  try {
    return sessionStorage.getItem(DYNAMIC_IMPORT_RELOAD_KEY) !== "1";
  } catch {
    // Storage blocked (private mode, sandboxed iframe): allow the one reload.
    return true;
  }
};

const markDynamicImportReloaded = (): void => {
  try {
    sessionStorage.setItem(DYNAMIC_IMPORT_RELOAD_KEY, "1");
  } catch {
    // Storage unavailable: the reload still runs, only the loop guard is lost.
  }
};

const setupDynamicImportRecovery = (): void => {
  // Internal UI ships with frequent breaking changes, so if a stale tab hits
  // missing hashed assets we prefer a single automatic refresh to align to
  // the latest build. The session guard avoids infinite reload loops when the
  // failure is due to transient network issues instead of a version mismatch.
  window.addEventListener("vite:preloadError", () => {
    if (shouldReloadAfterDynamicImportFailure()) {
      markDynamicImportReloaded();
      window.location.reload();
    }
  });

  window.addEventListener(
    "unhandledrejection",
    (event: PromiseRejectionEvent) => {
      const { reason } = event;
      if (reason instanceof Error && isDynamicImportFailure(reason)) {
        if (shouldReloadAfterDynamicImportFailure()) {
          // Only claim the rejection when a reload really follows: otherwise
          // the default reporting is the only trace of a still-broken page.
          event.preventDefault();
          markDynamicImportReloaded();
          window.location.reload();
        }
      }
    },
  );
};

setupDynamicImportRecovery();
installSessionExpiryInterceptor();
createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <ErrorBoundary>
      <PluginSystemProvider>
        <App />
      </PluginSystemProvider>
    </ErrorBoundary>
  </StrictMode>,
);
