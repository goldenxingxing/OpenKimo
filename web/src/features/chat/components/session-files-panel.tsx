import { type MouseEvent, useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  AlertTriangleIcon,
  ChevronLeftIcon,
  ChevronRightIcon,
  DownloadIcon,
  FileTextIcon,
  FolderIcon,
  Loader2Icon,
  PanelRightCloseIcon,
  RefreshCwIcon,
} from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import type { SessionFileEntry } from "@/hooks/useSessions";
import { getAuthHeader } from "@/lib/auth";
import { cn } from "@/lib/utils";

type SessionFilesPanelProps = {
  className?: string;
  sessionId: string;
  workDir?: string | null;
  onClose: () => void;
  onListSessionDirectory?: (
    sessionId: string,
    path?: string,
  ) => Promise<SessionFileEntry[]>;
  onGetSessionFileUrl?: (sessionId: string, path: string) => string;
};

const FILE_SIZE_UNITS = ["B", "KB", "MB", "GB", "TB"];

function formatFileSize(size?: number): string | null {
  if (size === null || size === undefined) {
    return null;
  }
  if (size === 0) {
    return "0 B";
  }
  let value = size;
  let unitIndex = 0;
  while (value >= 1024 && unitIndex < FILE_SIZE_UNITS.length - 1) {
    value /= 1024;
    unitIndex += 1;
  }
  const precision = value >= 10 ? 0 : 1;
  return `${value.toFixed(precision)} ${FILE_SIZE_UNITS[unitIndex]}`;
}

function joinSessionPath(basePath: string, name: string): string {
  return basePath === "." ? name : `${basePath}/${name}`;
}

function getParentPath(path: string): string {
  if (path === ".") {
    return ".";
  }
  const parts = path.split("/").filter(Boolean);
  parts.pop();
  return parts.length > 0 ? parts.join("/") : ".";
}

function getDisplayPath(path: string): string {
  return path === "." ? "." : `./${path}`;
}

// File System Access API, typed locally: not every lib.dom version ships it
// and it exists only in Chromium browsers, so callers feature-detect.
type SaveFilePickerHandle = {
  createWritable: () => Promise<{
    write: (data: Blob) => Promise<void>;
    close: () => Promise<void>;
    abort: (reason?: unknown) => Promise<void>;
  }>;
};

type SaveFilePicker = (options: {
  suggestedName?: string;
}) => Promise<SaveFilePickerHandle>;

function getSaveFilePicker(): SaveFilePicker | null {
  const picker = (
    window as Window & { showSaveFilePicker?: SaveFilePicker }
  ).showSaveFilePicker;
  // `Window` methods brand-check `this`: calling the detached function throws
  // "Illegal invocation" in real Chromium (tests using vi.fn() never notice).
  return typeof picker === "function" ? picker.bind(window) : null;
}

function isPickerCancel(error: unknown): boolean {
  return error instanceof DOMException && error.name === "AbortError";
}

export function SessionFilesPanel({
  className,
  sessionId,
  workDir,
  onClose,
  onListSessionDirectory,
  onGetSessionFileUrl,
}: SessionFilesPanelProps) {
  const { t } = useTranslation("chat");
  const [currentPath, setCurrentPath] = useState(".");
  // currentPath is plain state, so without a remounting key it would survive
  // a sessionId change and the new session would open in the old session's
  // subdirectory. Adjust during render (the React-endorsed pattern) so no
  // listing is ever requested for a stale path in the new session.
  const [prevSessionId, setPrevSessionId] = useState(sessionId);
  if (prevSessionId !== sessionId) {
    setPrevSessionId(sessionId);
    setCurrentPath(".");
  }
  const [entries, setEntries] = useState<SessionFileEntry[]>([]);
  // Which directory `entries` actually came from. setCurrentPath applies at
  // once and the listing arrives later, so the previous directory's entries
  // were rendered against the new path: joinSessionPath then produced paths
  // that never existed, and clicking one navigated into nothing.
  const [entriesPath, setEntriesPath] = useState<{
    sessionId: string;
    path: string;
  } | null>(null);
  const entriesAreCurrent =
    entriesPath?.sessionId === sessionId && entriesPath.path === currentPath;
  const visibleEntries = entriesAreCurrent ? entries : [];
  const [isLoading, setIsLoading] = useState(false);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [loadError, setLoadError] = useState<{
    sessionId: string;
    path: string;
    message: string;
  } | null>(null);
  const error =
    loadError?.sessionId === sessionId && loadError.path === currentPath
      ? loadError.message
      : null;
  // A failed refresh keeps the listing already on screen: the error replaces the
  // panel only when there is no current directory data to show.
  const errorReplacesList = Boolean(error) && !entriesAreCurrent;
  const refreshError = error && entriesAreCurrent ? error : null;
  // currentPath changes a frame before loadDirectory's effect sets isLoading;
  // until entries match currentPath we are effectively loading.
  const effectiveLoading =
    isLoading ||
    (!(entriesAreCurrent || error) && Boolean(onListSessionDirectory));
  const [downloadError, setDownloadError] = useState<{
    sessionId: string;
    path: string;
    filename: string;
    message: string;
  } | null>(null);
  const visibleDownloadError =
    downloadError?.sessionId === sessionId && downloadError.path === currentPath
      ? downloadError
      : null;
  const requestIdRef = useRef(0);

  // biome-ignore lint/correctness/useExhaustiveDependencies: sessionId/currentPath are reset triggers, not values the effect reads
  useEffect(() => {
    // A failure belongs to the directory it happened in: navigating away hides
    // it, and navigating back must not resurrect a stale banner.
    setDownloadError(null);
  }, [sessionId, currentPath]);

  const loadDirectory = useCallback(
    async (path: string, refresh = false) => {
      if (!onListSessionDirectory) {
        return;
      }
      const requestId = requestIdRef.current + 1;
      requestIdRef.current = requestId;

      if (refresh) {
        setIsRefreshing(true);
      } else {
        setIsLoading(true);
      }
      setLoadError(null);

      try {
        const nextEntries = await onListSessionDirectory(sessionId, path);
        if (requestId !== requestIdRef.current) {
          return;
        }
        setEntries(nextEntries);
        setEntriesPath({ sessionId, path });
      } catch (loadError) {
        if (requestId !== requestIdRef.current) {
          return;
        }
        setLoadError({
          sessionId,
          path,
          message:
            loadError instanceof Error
              ? loadError.message
              : t("files.loadFailed"),
        });
      } finally {
        if (requestId === requestIdRef.current) {
          setIsLoading(false);
          setIsRefreshing(false);
        }
      }
    },
    [onListSessionDirectory, sessionId, t],
  );

  useEffect(() => {
    loadDirectory(currentPath).catch(() => undefined);
  }, [currentPath, loadDirectory]);

  const handleRefresh = useCallback(() => {
    loadDirectory(currentPath, true).catch(() => undefined);
  }, [currentPath, loadDirectory]);

  const handleDownload = useCallback(
    async (
      event: MouseEvent<HTMLAnchorElement>,
      path: string,
      filename: string,
    ) => {
      event.preventDefault();
      if (!onGetSessionFileUrl) return;
      setDownloadError(null);
      try {
        const picker = getSaveFilePicker();
        if (picker) {
          // Stream straight to disk via the File System Access API: a large
          // file never has to fit in memory as a single blob. The picker is
          // opened first, while the click's user activation is still live.
          let handle: SaveFilePickerHandle;
          try {
            handle = await picker({ suggestedName: filename });
          } catch (pickerError) {
            // The user closing the save dialog is a choice, not a failure.
            if (isPickerCancel(pickerError)) return;
            throw pickerError;
          }
          const response = await fetch(onGetSessionFileUrl(sessionId, path), {
            credentials: "include",
            headers: getAuthHeader(),
          });
          if (!response.ok) {
            throw new Error(
              t("files.downloadFailedWithStatus", { status: response.status }),
            );
          }
          const writable = await handle.createWritable();
          try {
            if (response.body) {
              await response.body.pipeTo(
                writable as unknown as WritableStream,
              );
            } else {
              // No readable stream (e.g. an opaque response): fall back to
              // buffering this one response.
              await writable.write(await response.blob());
              await writable.close();
            }
          } catch (streamError) {
            // Leave no partial file behind on a mid-stream failure.
            await writable.abort(streamError).catch(() => undefined);
            throw streamError;
          }
          return;
        }
        // Fallback for browsers without the File System Access API: buffer
        // the file as a blob and hand it to a temporary anchor.
        const response = await fetch(onGetSessionFileUrl(sessionId, path), {
          credentials: "include",
          headers: getAuthHeader(),
        });
        if (!response.ok) {
          throw new Error(
            t("files.downloadFailedWithStatus", { status: response.status }),
          );
        }
        const objectUrl = URL.createObjectURL(await response.blob());
        const link = document.createElement("a");
        try {
          link.href = objectUrl;
          link.download = filename;
          link.style.display = "none";
          document.body.appendChild(link);
          link.click();
        } finally {
          link.remove();
          // Some browsers only start consuming the blob URL asynchronously
          // after click(); revoking it in the same task can cancel the
          // download before it begins. Defer revocation so the browser gets
          // a chance to start the download first.
          window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
        }
      } catch (error) {
        setDownloadError({
          sessionId,
          path: currentPath,
          filename,
          message:
            error instanceof Error ? error.message : t("files.downloadFailed"),
        });
      }
    },
    [onGetSessionFileUrl, sessionId, currentPath, t],
  );

  const handleOpenDirectory = useCallback((path: string) => {
    setCurrentPath(path);
  }, []);

  const handleGoUp = useCallback(() => {
    setCurrentPath((path) => getParentPath(path));
  }, []);

  // Action selection for a row, kept out of the JSX so the
  // directory / downloadable-file / non-downloadable-file branches stay
  // scannable without a chained ternary.
  const renderEntryAction = (entry: SessionFileEntry, itemPath: string) => {
    if (entry.type === "directory") {
      return (
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          className="shrink-0"
          onClick={() => handleOpenDirectory(itemPath)}
          aria-label={t("files.openDir", { name: entry.name })}
        >
          <ChevronRightIcon className="size-3.5" />
        </Button>
      );
    }
    if (!onGetSessionFileUrl) {
      return null;
    }
    return (
      <Button
        asChild
        variant="ghost"
        size="icon-xs"
        className="shrink-0"
      >
        <a
          href={onGetSessionFileUrl(sessionId, itemPath)}
          download={entry.name}
          onClick={(event) => handleDownload(event, itemPath, entry.name)}
          aria-label={t("files.download", { name: entry.name })}
        >
          <DownloadIcon className="size-3.5" />
        </a>
      </Button>
    );
  };

  return (
    <aside
      className={cn(
        "flex h-full min-h-0 flex-col bg-background/95 backdrop-blur supports-backdrop-filter:bg-background/85",
        className,
      )}
    >
      <div className="border-b px-3 py-3">
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <h2 className="text-sm font-semibold">{t("files.title")}</h2>
              <Badge variant="secondary">{visibleEntries.length}</Badge>
            </div>
            <p
              className="mt-1 truncate text-xs text-muted-foreground"
              title={workDir ?? undefined}
            >
              {workDir ?? t("files.currentWorkDir")}
            </p>
          </div>
          <div className="flex items-center gap-1">
            <Button
              type="button"
              variant="ghost"
              size="icon-xs"
              onClick={handleRefresh}
              disabled={effectiveLoading || isRefreshing}
              aria-label={t("files.refresh")}
            >
              <RefreshCwIcon
                className={cn(
                  "size-3.5",
                  (effectiveLoading || isRefreshing) && "animate-spin",
                )}
              />
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="icon-xs"
              onClick={onClose}
              aria-label={t("files.close")}
            >
              <PanelRightCloseIcon className="size-3.5" />
            </Button>
          </div>
        </div>

        <div className="mt-3 flex items-center gap-2">
          <Button
            type="button"
            variant="secondary"
            size="xs"
            onClick={handleGoUp}
            disabled={currentPath === "." || effectiveLoading}
          >
            <ChevronLeftIcon className="size-3.5" />
            {t("files.up")}
          </Button>
          {currentPath !== "." ? (
            <Button
              type="button"
              variant="ghost"
              size="xs"
              onClick={() => setCurrentPath(".")}
              disabled={effectiveLoading}
            >
              {t("files.root")}
            </Button>
          ) : null}
        </div>

        <div
          className="mt-2 truncate rounded-md border bg-muted/40 px-2.5 py-2 text-xs text-muted-foreground"
          title={getDisplayPath(currentPath)}
        >
          {getDisplayPath(currentPath)}
        </div>
      </div>

      <ScrollArea className="min-h-0 flex-1 [&>[data-radix-scroll-area-viewport]>div]:!block">
        <div className="space-y-2 p-3">
          {effectiveLoading && visibleEntries.length === 0 ? (
            <div className="flex min-h-40 flex-col items-center justify-center gap-2 text-sm text-muted-foreground">
              <Loader2Icon className="size-5 animate-spin" />
              <span>{t("files.loading")}</span>
            </div>
          ) : null}

          {!effectiveLoading && errorReplacesList ? (
            <div className="rounded-xl border border-destructive/20 bg-destructive/5 p-4 text-sm">
              <div className="flex items-start gap-2">
                <AlertTriangleIcon className="mt-0.5 size-4 text-destructive" />
                <div className="min-w-0 flex-1">
                  <div className="font-medium text-foreground">
                    {t("files.loadDirFailed")}
                  </div>
                  <p className="mt-1 break-words text-muted-foreground">
                    {error}
                  </p>
                  <Button
                    type="button"
                    variant="outline"
                    size="xs"
                    className="mt-3"
                    onClick={handleRefresh}
                  >
                    {t("files.tryAgain")}
                  </Button>
                </div>
              </div>
            </div>
          ) : null}

          {refreshError ? (
            <div
              className="flex items-start gap-2 rounded-xl border border-destructive/20 bg-destructive/5 p-2.5 text-xs"
              role="alert"
            >
              <AlertTriangleIcon className="mt-0.5 size-3.5 shrink-0 text-destructive" />
              <div className="min-w-0 flex-1 break-words">
                <span className="font-medium text-foreground">
                  {t("files.loadDirFailed")}
                </span>{" "}
                <span className="text-muted-foreground">{refreshError}</span>
              </div>
              <Button
                type="button"
                variant="outline"
                size="xs"
                onClick={handleRefresh}
              >
                {t("files.tryAgain")}
              </Button>
            </div>
          ) : null}

          {visibleDownloadError ? (
            <p className="break-words text-sm text-destructive" role="alert">
              <span className="font-medium">
                {visibleDownloadError.filename}
              </span>
              {": "}
              <span>{visibleDownloadError.message}</span>
            </p>
          ) : null}

          {!(effectiveLoading || errorReplacesList || refreshError) &&
          entriesAreCurrent &&
          entries.length === 0 ? (
            <div className="flex min-h-40 flex-col items-center justify-center gap-2 rounded-xl border border-dashed text-sm text-muted-foreground">
              <FolderIcon className="size-5" />
              <span>{t("files.emptyDir")}</span>
            </div>
          ) : null}

          {visibleEntries.map((entry) => {
                const itemPath = joinSessionPath(currentPath, entry.name);
                const sizeLabel = formatFileSize(entry.size);
                const isDirectory = entry.type === "directory";

                return (
                  <div
                    key={`${entry.type}:${itemPath}`}
                    className="flex min-w-0 items-center gap-2 rounded-xl border bg-card/60 px-2.5 py-2"
                  >
                    {isDirectory ? (
                      <FolderIcon className="size-4 shrink-0 text-muted-foreground" />
                    ) : (
                      <FileTextIcon className="size-4 shrink-0 text-muted-foreground" />
                    )}

                    <div className="min-w-0 flex-1">
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <div className="block max-w-full truncate text-sm font-medium">
                            {entry.name}
                          </div>
                        </TooltipTrigger>
                        <TooltipContent side="top" className="max-w-xs break-all">
                          {entry.name}
                        </TooltipContent>
                      </Tooltip>
                      <div className="text-xs text-muted-foreground">
                        {isDirectory
                          ? t("files.directory")
                          : sizeLabel ?? t("files.fileLabel")}
                      </div>
                    </div>

                    {renderEntryAction(entry, itemPath)}
                  </div>
                );
              })}
        </div>
      </ScrollArea>
    </aside>
  );
}
