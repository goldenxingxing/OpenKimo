import { useCallback, useEffect, useRef, useState } from "react";
import { apiClient } from "@/lib/apiClient";
import type {
  GlobalConfig,
  UpdateGlobalConfigRequest,
  UpdateGlobalConfigResponse,
} from "@/lib/api/models";

type UpdateGlobalConfigArgs = {
  defaultModel?: string;
  defaultThinking?: boolean;
  restartRunningSessions?: boolean;
  forceRestartBusySessions?: boolean;
};

type ConfigUpdateEventDetail = {
  source?: number;
};

export type UseGlobalConfigReturn = {
  config: GlobalConfig | null;
  isLoading: boolean;
  isUpdating: boolean;
  error: string | null;
  refresh: () => Promise<void>;
  update: (args: UpdateGlobalConfigArgs) => Promise<UpdateGlobalConfigResponse>;
};

let instanceCounter = 0;

export function useGlobalConfig(): UseGlobalConfigReturn {
  const [config, setConfig] = useState<GlobalConfig | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [isUpdating, setIsUpdating] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [instanceId] = useState(() => {
    instanceCounter += 1;
    return instanceCounter;
  });

  const isInitializedRef = useRef(false);
  const lastRefreshAtRef = useRef(0);
  const requestSeqRef = useRef(0);
  // Tracks the non-quiet request that currently owns the `isLoading` flag so a
  // superseding quiet refresh cannot leave `isLoading` stuck at true.
  const loadingOwnerRef = useRef<number | null>(null);
  // Tracks the most recent `update()` call so an older concurrent update cannot
  // clear the error reported by a newer operation.
  const updateSeqRef = useRef(0);

  // Best-effort GET that reconciles local state with the server without
  // touching `error` (used after a failed mutation, which may still have been
  // persisted server-side) and without overriding newer results.
  const reconcile = useCallback(async () => {
    const seq = ++requestSeqRef.current;
    try {
      const nextConfig = await apiClient.config.getGlobalConfigApiConfigGet();
      if (seq !== requestSeqRef.current) return;
      setConfig(nextConfig);
      loadingOwnerRef.current = null;
      setIsLoading(false);
    } catch {
      // Keep the original mutation error; reconciliation is best-effort.
    }
  }, []);

  const refresh = useCallback(async (options?: { quiet?: boolean }) => {
    const seq = ++requestSeqRef.current;
    const quiet = options?.quiet ?? false;
    lastRefreshAtRef.current = Date.now();
    if (!quiet) {
      loadingOwnerRef.current = seq;
      setIsLoading(true);
    }
    setError(null);
    try {
      const nextConfig = await apiClient.config.getGlobalConfigApiConfigGet();
      if (seq !== requestSeqRef.current) return;
      setConfig(nextConfig);
    } catch (err) {
      if (seq !== requestSeqRef.current) return;
      const message =
        err instanceof Error ? err.message : "Failed to load global config";
      setError(message);
      console.error("[useGlobalConfig] Failed to load global config:", err);
    } finally {
      if (loadingOwnerRef.current === seq) {
        loadingOwnerRef.current = null;
        setIsLoading(false);
      }
    }
  }, []);

  const update = useCallback(
    async (
      args: UpdateGlobalConfigArgs,
    ): Promise<UpdateGlobalConfigResponse> => {
      const updateSeq = ++updateSeqRef.current;
      setIsUpdating(true);
      setError(null);
      try {
        const body: UpdateGlobalConfigRequest = {
          defaultModel: args.defaultModel ?? undefined,
          defaultThinking: args.defaultThinking ?? undefined,
          restartRunningSessions: args.restartRunningSessions ?? undefined,
          forceRestartBusySessions: args.forceRestartBusySessions ?? undefined,
        };

        const resp = await apiClient.config.updateGlobalConfigApiConfigPatch({
          updateGlobalConfigRequest: body,
        });
        // Invalidate any refresh issued before this update resolved so its
        // older snapshot cannot overwrite the updated config.
        requestSeqRef.current += 1;
        loadingOwnerRef.current = null;
        setConfig(resp.config);
        setIsLoading(false);
        // A concurrent refresh that failed while this update was in flight
        // reported an error for a stale snapshot; the update just succeeded, so
        // drop it unless a newer operation has since taken over.
        if (updateSeq === updateSeqRef.current) {
          setError(null);
        }
        // Let other hook instances in this window pick up the new config even
        // when no session-status broadcast fires.
        window.dispatchEvent(
          new CustomEvent<ConfigUpdateEventDetail>("kimo:config-update", {
            detail: { source: instanceId },
          }),
        );
        return resp;
      } catch (err) {
        const message =
          err instanceof Error ? err.message : "Failed to update global config";
        setError(message);
        console.error("[useGlobalConfig] Failed to update global config:", err);
        // The server persists the config before restarting workers, so a failed
        // PATCH may still have been applied; reconcile in the background.
        reconcile().catch(() => undefined);
        throw err;
      } finally {
        setIsUpdating(false);
      }
    },
    [instanceId, reconcile],
  );

  useEffect(() => {
    if (isInitializedRef.current) {
      return;
    }
    isInitializedRef.current = true;
    refresh();
  }, [refresh]);

  // Re-fetch config when another instance in this window changes it.
  useEffect(() => {
    const handler = (event: Event) => {
      const detail = (event as CustomEvent<ConfigUpdateEventDetail>).detail;
      if (detail?.source === instanceId) {
        return;
      }
      refresh();
    };
    window.addEventListener("kimo:config-update", handler);
    return () => window.removeEventListener("kimo:config-update", handler);
  }, [instanceId, refresh]);

  // Re-fetch config when the window regains focus or becomes visible again.
  // In the desktop app, switching back from the native Settings window
  // triggers focus; this picks up config changes made outside this page
  // (e.g. Settings saved -> backend restarted). Throttled so bursts of
  // focus/visibility events only trigger one request.
  useEffect(() => {
    const MIN_INTERVAL_MS = 2000;
    const maybeRefresh = () => {
      if (document.visibilityState !== "visible") {
        return;
      }
      if (Date.now() - lastRefreshAtRef.current < MIN_INTERVAL_MS) {
        return;
      }
      refresh({ quiet: true });
    };
    window.addEventListener("focus", maybeRefresh);
    document.addEventListener("visibilitychange", maybeRefresh);
    return () => {
      window.removeEventListener("focus", maybeRefresh);
      document.removeEventListener("visibilitychange", maybeRefresh);
    };
  }, [refresh]);

  return {
    config,
    isLoading,
    isUpdating,
    error,
    refresh,
    update,
  };
}
