import { useState, useCallback, useEffect, useRef } from "react";
import { toast } from "sonner";
import type {
  Session,
  UploadSessionFileResponse,
  SessionStatus,
} from "../lib/api/models";
import i18n from "../i18n";
import { SessionFromJSON } from "../lib/api/models/Session";
import { apiClient } from "../lib/apiClient";
import { getAuthHeader } from "../lib/auth";
import {
  isFetchError,
  retrySessionListRequest,
} from "../lib/session-list-request";
import { formatRelativeTime, getApiBaseUrl } from "./utils";

// Regex patterns for path normalization
const LEADING_DOT_SLASH_REGEX = /^\.\/+/;
const LEADING_SLASH_REGEX = /^\/+/;

/**
 * Background-task counters the sessions API appends to SessionStatus. The
 * generated SessionStatus mapper drops unknown fields, so these are
 * re-attached from the raw response in refreshSessions/refreshSession.
 */
export type SessionStatusWithBackground = SessionStatus & {
  background_tasks?: number;
  background_interrupted?: number;
};

export type SessionWithBackground = Omit<Session, "status"> & {
  status?: SessionStatusWithBackground | null;
};

export type SessionFileEntry = {
  name: string;
  type: "directory" | "file";
  size?: number;
};

type UseSessionsReturn = {
  /** List of sessions (API Session type) */
  sessions: SessionWithBackground[];
  /** List of archived sessions */
  archivedSessions: SessionWithBackground[];
  /** Currently selected session ID */
  selectedSessionId: string;
  /** Loading state */
  isLoading: boolean;
  /** Loading state for archived sessions */
  isLoadingArchived: boolean;
  /** Error message if any */
  error: string | null;
  /** Refresh sessions list from API */
  refreshSessions: () => Promise<void>;
  /** Refresh archived sessions list from API */
  refreshArchivedSessions: () => Promise<void>;
  /** Load more sessions for pagination */
  loadMoreSessions: () => Promise<void>;
  /** Load more archived sessions for pagination */
  loadMoreArchivedSessions: () => Promise<void>;
  /** Whether there are more sessions to load */
  hasMoreSessions: boolean;
  /** Whether there are more archived sessions to load */
  hasMoreArchivedSessions: boolean;
  /** Loading state for pagination */
  isLoadingMore: boolean;
  /** Loading state for archived pagination */
  isLoadingMoreArchived: boolean;
  /** Current search query */
  searchQuery: string;
  /** Update search query */
  setSearchQuery: (query: string) => void;
  /** Refresh a single session's data from API */
  refreshSession: (sessionId: string) => Promise<SessionWithBackground | null>;
  /** Create a new session */
  createSession: (
    workDir?: string,
    createDir?: boolean,
    thinking?: boolean,
    agentName?: string | null,
    model?: string | null,
    yolo?: boolean,
  ) => Promise<Session>;
  /** Update a session's per-session model override */
  updateSessionModel: (sessionId: string, model: string) => Promise<boolean>;
  /** Delete a session by ID */
  deleteSession: (sessionId: string) => Promise<boolean>;
  /** Select a session */
  selectSession: (sessionId: string) => void;
  /** Apply a runtime session status update */
  applySessionStatus: (status: SessionStatus) => void;
  /** Get formatted relative time for a session */
  getRelativeTime: (session: Session) => string;
  /** Upload a file to a session's work_dir */
  uploadSessionFile: (
    sessionId: string,
    file: File,
  ) => Promise<UploadSessionFileResponse>;
  /** List files in a session's work_dir path */
  listSessionDirectory: (
    sessionId: string,
    path?: string,
  ) => Promise<SessionFileEntry[]>;
  /** Get a file from a session's work_dir */
  getSessionFile: (sessionId: string, path: string) => Promise<Blob>;
  /** Get the URL for a session file (for direct access/download) */
  getSessionFileUrl: (sessionId: string, path: string) => string;
  /** Fetch available work directories */
  fetchWorkDirs: () => Promise<string[]>;
  /** Fetch the startup directory */
  fetchStartupDir: () => Promise<string>;
  /** Rename a session */
  renameSession: (sessionId: string, title: string) => Promise<boolean>;
  /** Generate title using AI (backend reads messages from wire.jsonl) */
  generateTitle: (sessionId: string) => Promise<string | null>;
  /** Archive a session */
  archiveSession: (sessionId: string) => Promise<boolean>;
  /** Unarchive a session */
  unarchiveSession: (sessionId: string) => Promise<boolean>;
  /** Bulk archive sessions */
  bulkArchiveSessions: (sessionIds: string[]) => Promise<number>;
  /** Bulk unarchive sessions */
  bulkUnarchiveSessions: (sessionIds: string[]) => Promise<number>;
  /** Bulk delete sessions */
  bulkDeleteSessions: (sessionIds: string[]) => Promise<number>;
  /** Fork a session at a specific turn index */
  forkSession: (sessionId: string, turnIndex: number) => Promise<Session>;
};

export const normalizeSessionPath = (value?: string): string => {
  if (!value || value === "/" || value === ".") {
    return ".";
  }
  const stripped = value
    .replace(LEADING_DOT_SLASH_REGEX, "")
    .replace(LEADING_SLASH_REGEX, "");
  return stripped === "" ? "." : stripped;
};

const PAGE_SIZE = 100;
const AUTO_REFRESH_MS = 30_000;
const SEARCH_DEBOUNCE_MS = 300;

// The generated SessionStatus mapper drops fields it does not know; read the
// background-task counters straight from the raw status JSON instead.
const readBackgroundCounts = (
  rawStatus: unknown,
): Pick<SessionStatusWithBackground, "background_tasks" | "background_interrupted"> => {
  const read = (key: "background_tasks" | "background_interrupted"):
    | number
    | undefined =>
    typeof rawStatus === "object" &&
    rawStatus !== null &&
    typeof (rawStatus as Record<string, unknown>)[key] === "number"
      ? ((rawStatus as Record<string, unknown>)[key] as number)
      : undefined;
  return {
    background_tasks: read("background_tasks"),
    background_interrupted: read("background_interrupted"),
  };
};

const mapSessionWithBackground = (
  session: Session,
  rawStatus: unknown,
): SessionWithBackground =>
  session.status
    ? {
        ...session,
        status: { ...session.status, ...readBackgroundCounts(rawStatus) },
      }
    : session;

const mapSessionList = (
  mappedSessions: Session[],
  rawPayload: unknown,
): SessionWithBackground[] =>
  mappedSessions.map((session, index) =>
    mapSessionWithBackground(
      session,
      Array.isArray(rawPayload)
        ? (rawPayload[index] as Record<string, unknown> | undefined)?.status
        : undefined,
    ),
  );

export const mapArchivedSessionList = (
  data: unknown,
): SessionWithBackground[] =>
  Array.isArray(data)
    ? data.map((item: Record<string, unknown>) =>
        mapSessionWithBackground(SessionFromJSON(item), item.status),
      )
    : [];

const statusUpdatedAt = (status: SessionStatus | null | undefined): number => {
  const value = status?.updatedAt as unknown;
  if (value instanceof Date) {
    return value.getTime();
  }
  if (typeof value === "number") {
    return value;
  }
  if (typeof value === "string") {
    const parsed = Date.parse(value);
    return Number.isNaN(parsed) ? 0 : parsed;
  }
  return 0;
};

/**
 * Whether *incoming* is at least as recent as *current*. A refresh response
 * can resolve after the stream already delivered a newer status (e.g. the
 * terminal `idle`), and that older snapshot must not overwrite it. `seq`
 * restarts when the worker restarts, so `updatedAt` is compared first.
 */
export const isNewerStatus = (
  incoming: SessionStatus | null | undefined,
  current: SessionStatus | null | undefined,
): boolean => {
  if (!incoming) {
    return false;
  }
  if (!current) {
    return true;
  }
  const incomingAt = statusUpdatedAt(incoming);
  const currentAt = statusUpdatedAt(current);
  if (incomingAt !== currentAt) {
    return incomingAt > currentAt;
  }
  return (incoming.seq ?? 0) >= (current.seq ?? 0);
};

export const mergeRuntimeStatus = (
  session: SessionWithBackground,
  status: SessionStatus,
): SessionWithBackground => {
  if (session.status && !isNewerStatus(status, session.status)) {
    return session;
  }
  return {
    ...session,
    status: { ...session.status, ...status },
  };
};

export const fetchSessionPages = async (
  targetCount: number,
  fetchPage: (limit: number, offset: number) => Promise<SessionWithBackground[]>,
): Promise<{ sessions: SessionWithBackground[]; hasMore: boolean }> => {
  const sessions: SessionWithBackground[] = [];
  let hasMore = true;
  while (sessions.length < targetCount) {
    const limit = Math.min(500, targetCount - sessions.length);
    const page = await fetchPage(limit, sessions.length);
    sessions.push(...page);
    if (page.length < limit) {
      hasMore = false;
      break;
    }
  }
  return { sessions, hasMore };
};

/**
 * Shared builder for `/api/sessions/{id}...` URLs. Centralises the base-URL
 * join and the sessionId encoding so no caller can paste a raw id into a
 * path (where `/`, `?`, `#` would corrupt the URL).
 */
export const buildSessionApiUrl = (
  sessionId: string,
  subPath: string,
): string =>
  `${getApiBaseUrl()}/api/sessions/${encodeURIComponent(sessionId)}${subPath}`;

export const buildSessionFileUrl = (
  sessionId: string,
  path: string,
): string =>
  buildSessionApiUrl(sessionId, `/files/${encodeURIComponent(path)}`);

/**
 * Raw fetch shared by the session mutations (PATCH / DELETE / POST
 * sub-actions) that the generated client does not cover. Sends a JSON body
 * with its Content-Type when one is given and always carries the auth
 * header. Callers decide how to treat `!ok`: most surface the server's
 * detail via throwSessionMutationError, some special-case a status first.
 */
export const requestSessionMutation = (
  sessionId: string,
  method: "PATCH" | "DELETE" | "POST",
  body?: unknown,
  subPath = "",
): Promise<Response> =>
  fetch(buildSessionApiUrl(sessionId, subPath), {
    method,
    headers: {
      ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
      ...getAuthHeader(),
    },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });

/**
 * Fail a session mutation with the server's error detail when it has one,
 * falling back to the caller's message.
 */
export const throwSessionMutationError = async (
  response: Response,
  fallbackMessage: string,
): Promise<never> => {
  const detail = await readMutationErrorDetail(response);
  throw new Error(detail || fallbackMessage);
};

const selectionAfterSessionDelete = (
  selectedSessionId: string,
  deletedSessionId: string,
  remainingActive: SessionWithBackground[],
  wasArchived: boolean,
): string => {
  if (selectedSessionId !== deletedSessionId) {
    return selectedSessionId;
  }
  return wasArchived ? "" : (remainingActive[0]?.sessionId ?? "");
};

export const mergeUniqueSessions = (
  current: SessionWithBackground[],
  incoming: SessionWithBackground[],
): SessionWithBackground[] => {
  const seen = new Set(current.map((session) => session.sessionId));
  const next = [...current];
  for (const session of incoming) {
    if (!seen.has(session.sessionId)) {
      seen.add(session.sessionId);
      next.push(session);
    }
  }
  return next;
};

/**
 * Insert a session into a list the server returns sorted by lastUpdated
 * descending. Prepending an arbitrary refreshed session broke that order and
 * jumped it to the top until the next full refresh.
 */
export const insertSessionByLastUpdated = (
  current: SessionWithBackground[],
  session: SessionWithBackground,
): SessionWithBackground[] => {
  const index = current.findIndex(
    (entry) => entry.lastUpdated.getTime() < session.lastUpdated.getTime(),
  );
  return index === -1
    ? [...current, session]
    : [...current.slice(0, index), session, ...current.slice(index)];
};

export const isDirectoryResponse = (response: Response): boolean =>
  (response.headers.get("content-type") ?? "").includes("application/json") &&
  !response.headers.has("content-disposition");

export const readMutationErrorDetail = async (
  response: Response,
): Promise<string | null> => {
  try {
    const data: unknown = await response.json();
    if (data !== null && typeof data === "object" && "detail" in data) {
      return typeof data.detail === "string" ? data.detail : null;
    }
  } catch {
    // An empty or non-JSON error body must not replace the HTTP failure.
  }
  return null;
};

/**
 * Custom error class for directory not found
 */
export class DirectoryNotFoundError extends Error {
  isDirectoryNotFound = true;
  constructor(message: string) {
    super(message);
    this.name = "DirectoryNotFoundError";
  }
}

/**
 * Hook for managing sessions with real API calls
 */
export function useSessions(): UseSessionsReturn {
  // Sessions list (using API Session type)
  const [sessions, setSessions] = useState<SessionWithBackground[]>([]);
  const sessionsRef = useRef(sessions);
  sessionsRef.current = sessions;

  // Archived sessions list
  const [archivedSessions, setArchivedSessions] = useState<SessionWithBackground[]>([]);
  const archivedSessionsRef = useRef(archivedSessions);
  archivedSessionsRef.current = archivedSessions;
  //: Which refresh is the current one; see refreshSessions.
  const refreshSequenceRef = useRef(0);
  //: How many sessions are on screen, so a refresh can ask for that many.
  const loadedCountRef = useRef(0);
  const loadMoreInFlightRef = useRef(false);
  //: Server rows already consumed by the paginated list for the current
  //: search query. Kept apart from `sessions.length` because sessions inserted
  //: out of page (deep-link select, create, fork) must not shift the offset.
  const serverOffsetRef = useRef(0);
  const archivedRefreshSequenceRef = useRef(0);
  const archivedLoadMoreInFlightRef = useRef(false);
  //: Bumped by every mutation that changes list membership (create/fork/
  //: delete/archive/bulk). A list response whose snapshot predates the
  //: mutation is discarded instead of overwriting the newer state.
  const listMutationGenerationRef = useRef(0);
  const archivedMutationGenerationRef = useRef(0);
  //: Per-session request ordering for refreshSession. Deleting a session
  //: bumps its generation so an in-flight response cannot reinsert it.
  const sessionRefreshGenerationRef = useRef(new Map<string, number>());

  // Currently selected session
  const [selectedSessionId, setSelectedSessionId] = useState<string>("");

  // Loading and error states
  const [isLoading, setIsLoading] = useState(false);
  // Mutations (create/delete) and the list refresh all drive the one visible
  // isLoading flag. Count the in-flight operations so whichever finishes
  // first cannot clear the flag while another is still running.
  const loadingCountRef = useRef(0);
  const beginLoading = useCallback(() => {
    loadingCountRef.current += 1;
    setIsLoading(true);
  }, []);
  const endLoading = useCallback(() => {
    loadingCountRef.current = Math.max(0, loadingCountRef.current - 1);
    if (loadingCountRef.current === 0) {
      setIsLoading(false);
    }
  }, []);
  const [isLoadingMore, setIsLoadingMore] = useState(false);
  const [isLoadingArchived, setIsLoadingArchived] = useState(false);
  const [isLoadingMoreArchived, setIsLoadingMoreArchived] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [hasMoreSessions, setHasMoreSessions] = useState(true);
  const [hasMoreArchivedSessions, setHasMoreArchivedSessions] = useState(true);
  const [searchQuery, setSearchQuery] = useState("");
  const lastRefreshRef = useRef(0);

  /**
   * Refresh sessions list from API
   */
  const refreshSessions = useCallback(async () => {
    beginLoading();
    setIsLoadingMore(false);
    setError(null);

    const requestId = refreshSequenceRef.current + 1;
    refreshSequenceRef.current = requestId;
    const mutationGeneration = listMutationGenerationRef.current;
    const targetCount = Math.max(PAGE_SIZE, loadedCountRef.current);

    try {
      const result = await fetchSessionPages(targetCount, async (limit, offset) => {
        const response = await retrySessionListRequest(() =>
          apiClient.sessions.listSessionsApiSessionsGetRaw({
            limit,
            offset,
            q: searchQuery.trim() || undefined,
          }),
        );
        const rawPayload: unknown = await response.raw.clone().json();
        return mapSessionList(await response.value(), rawPayload);
      });

      if (
        requestId !== refreshSequenceRef.current ||
        mutationGeneration !== listMutationGenerationRef.current
      ) {
        return;
      }

      const existingById = new Map(
        sessionsRef.current.map((session) => [session.sessionId, session]),
      );
      const mergedSessions = result.sessions.map((session) => {
        const previous = existingById.get(session.sessionId);
        if (
          previous?.status &&
          session.status &&
          !isNewerStatus(session.status, previous.status)
        ) {
          // Keep the newer runtime status the stream already delivered.
          return { ...session, status: previous.status };
        }
        return session;
      });
      setSessions(mergedSessions);
      loadedCountRef.current = mergedSessions.length;
      serverOffsetRef.current = mergedSessions.length;
      setHasMoreSessions(result.hasMore);
      lastRefreshRef.current = Date.now();
    } catch (err) {
      if (
        requestId !== refreshSequenceRef.current ||
        mutationGeneration !== listMutationGenerationRef.current
      ) {
        return;
      }
      const message = isFetchError(err)
        ? i18n.t("toasts:session.networkError")
        : err instanceof Error
          ? err.message
          : "Failed to load sessions";
      setError(message);
      console.error("Failed to refresh sessions:", err);
    } finally {
      // Each beginLoading has exactly one endLoading; a superseding refresh
      // still holds its own count, so the flag stays up until it finishes.
      endLoading();
    }
  }, [beginLoading, endLoading, searchQuery]);

  const loadMoreSessions = useCallback(async () => {
    if (
      loadMoreInFlightRef.current ||
      isLoadingMore ||
      isLoading ||
      !hasMoreSessions ||
      pendingQueryRefreshRef.current
    ) {
      return;
    }
    loadMoreInFlightRef.current = true;
    const generation = refreshSequenceRef.current;
    const mutationGeneration = listMutationGenerationRef.current;
    setIsLoadingMore(true);
    setError(null);
    try {
      const offset = serverOffsetRef.current;
      const response =
        await apiClient.sessions.listSessionsApiSessionsGetRaw({
          limit: PAGE_SIZE,
          offset,
          q: searchQuery.trim() || undefined,
        });
      const rawPayload: unknown = await response.raw.clone().json();
      const moreSessions = mapSessionList(await response.value(), rawPayload);
      if (
        generation !== refreshSequenceRef.current ||
        mutationGeneration !== listMutationGenerationRef.current
      ) {
        return;
      }
      // Read the committed list via the ref instead of a setState updater:
      // the updater also wrote loadedCountRef, a side effect React may run
      // twice under StrictMode.
      const next = mergeUniqueSessions(sessionsRef.current, moreSessions);
      setSessions(next);
      loadedCountRef.current = next.length;
      // Advance by the server rows actually fetched, not by list growth.
      serverOffsetRef.current = offset + moreSessions.length;
      setHasMoreSessions(moreSessions.length === PAGE_SIZE);
      lastRefreshRef.current = Date.now();
    } catch (err) {
      if (
        generation !== refreshSequenceRef.current ||
        mutationGeneration !== listMutationGenerationRef.current
      ) {
        return;
      }
      const message =
        err instanceof Error ? err.message : "Failed to load more sessions";
      setError(message);
      console.error("Failed to load more sessions:", err);
    } finally {
      loadMoreInFlightRef.current = false;
      if (generation === refreshSequenceRef.current) {
        setIsLoadingMore(false);
      }
    }
  }, [hasMoreSessions, isLoading, isLoadingMore, searchQuery]);

  const applySessionStatus = useCallback((status: SessionStatus) => {
    const updateList = (current: SessionWithBackground[]) =>
      current.map((session) =>
        session.sessionId === status.sessionId
          ? mergeRuntimeStatus(session, status)
          : session,
      );
    setSessions(updateList);
    setArchivedSessions(updateList);
  }, []);

  /**
   * Refresh archived sessions list from API
   */
  const refreshArchivedSessions = useCallback(async () => {
    const requestId = archivedRefreshSequenceRef.current + 1;
    archivedRefreshSequenceRef.current = requestId;
    const mutationGeneration = archivedMutationGenerationRef.current;
    setIsLoadingArchived(true);
    setIsLoadingMoreArchived(false);
    setError(null);
    try {
      const basePath = getApiBaseUrl();
      const response = await fetch(
        `${basePath}/api/sessions/?archived=true&limit=${PAGE_SIZE}`,
        {
          headers: getAuthHeader(),
        },
      );
      if (!response.ok) {
        throw new Error("Failed to load archived sessions");
      }
      const data: unknown = await response.json();
      const archivedList = mapArchivedSessionList(data);
      if (
        requestId !== archivedRefreshSequenceRef.current ||
        mutationGeneration !== archivedMutationGenerationRef.current
      ) {
        return;
      }
      setArchivedSessions(archivedList);
      setHasMoreArchivedSessions(archivedList.length === PAGE_SIZE);
    } catch (err) {
      if (requestId === archivedRefreshSequenceRef.current) {
        // Surface the failure: without setError an archived-list failure was
        // only visible in the console and the list looked simply empty.
        const message =
          err instanceof Error ? err.message : "Failed to load archived sessions";
        setError(message);
        console.error("Failed to refresh archived sessions:", err);
      }
    } finally {
      if (requestId === archivedRefreshSequenceRef.current) {
        setIsLoadingArchived(false);
      }
    }
  }, []);

  /**
   * Load more archived sessions for pagination
   */
  const loadMoreArchivedSessions = useCallback(async () => {
    if (
      archivedLoadMoreInFlightRef.current ||
      isLoadingMoreArchived ||
      isLoadingArchived ||
      !hasMoreArchivedSessions
    ) {
      return;
    }
    archivedLoadMoreInFlightRef.current = true;
    const generation = archivedRefreshSequenceRef.current;
    const mutationGeneration = archivedMutationGenerationRef.current;
    setIsLoadingMoreArchived(true);
    setError(null);
    try {
      const basePath = getApiBaseUrl();
      const offset = archivedSessions.length;
      const response = await fetch(
        `${basePath}/api/sessions/?archived=true&limit=${PAGE_SIZE}&offset=${offset}`,
        {
          headers: getAuthHeader(),
        },
      );
      if (!response.ok) {
        throw new Error("Failed to load more archived sessions");
      }
      const data: unknown = await response.json();
      const moreArchived = mapArchivedSessionList(data);
      if (
        generation !== archivedRefreshSequenceRef.current ||
        mutationGeneration !== archivedMutationGenerationRef.current
      ) {
        return;
      }
      setArchivedSessions((current) =>
        mergeUniqueSessions(current, moreArchived),
      );
      setHasMoreArchivedSessions(moreArchived.length === PAGE_SIZE);
    } catch (err) {
      if (generation === archivedRefreshSequenceRef.current) {
        const message =
          err instanceof Error
            ? err.message
            : "Failed to load more archived sessions";
        setError(message);
        console.error("Failed to load more archived sessions:", err);
      }
    } finally {
      archivedLoadMoreInFlightRef.current = false;
      if (generation === archivedRefreshSequenceRef.current) {
        setIsLoadingMoreArchived(false);
      }
    }
  }, [
    archivedSessions.length,
    hasMoreArchivedSessions,
    isLoadingArchived,
    isLoadingMoreArchived,
  ]);

  // Refresh sessions list when search changes. refreshSessions is re-created
  // on every keystroke (it closes over searchQuery), so debounce it: without
  // the delay each key fired its own list request. The request-sequence
  // guard inside refreshSessions already discards stale responses; the timer
  // just stops most of them from being sent. The initial load stays immediate.
  const searchFirstRunRef = useRef(true);
  //: True while a debounced refresh for a new query is pending; blocks
  //: loadMoreSessions from paging the previous query's list in the meantime.
  const pendingQueryRefreshRef = useRef(false);
  useEffect(() => {
    if (searchFirstRunRef.current) {
      searchFirstRunRef.current = false;
      refreshSessions();
      return;
    }
    // Invalidate in-flight list requests for the previous query right away:
    // the debounce delays the new refresh, and until then those responses
    // would still pass the sequence guard and commit old-query rows.
    refreshSequenceRef.current += 1;
    pendingQueryRefreshRef.current = true;
    const handle = window.setTimeout(() => {
      pendingQueryRefreshRef.current = false;
      refreshSessions();
    }, SEARCH_DEBOUNCE_MS);
    return () => {
      window.clearTimeout(handle);
      pendingQueryRefreshRef.current = false;
    };
  }, [refreshSessions]);

  // Load archived sessions on initial mount (for showing the count)
  useEffect(() => {
    refreshArchivedSessions();
  }, [refreshArchivedSessions]);

  // Refresh when returning to the tab (throttled)
  useEffect(() => {
    const handleVisibilityChange = () => {
      if (document.visibilityState !== "visible") {
        return;
      }
      const now = Date.now();
      if (now - lastRefreshRef.current < 60_000) {
        return;
      }
      refreshSessions();
    };
    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () =>
      document.removeEventListener("visibilitychange", handleVisibilityChange);
  }, [refreshSessions]);

  // Periodic refresh to catch sessions created outside the web UI
  useEffect(() => {
    if (searchQuery.trim()) {
      return;
    }
    const interval = window.setInterval(() => {
      if (document.visibilityState !== "visible") {
        return;
      }
      if (isLoading || isLoadingMore) {
        return;
      }
      refreshSessions();
    }, AUTO_REFRESH_MS);
    return () => window.clearInterval(interval);
  }, [isLoading, isLoadingMore, refreshSessions, searchQuery]);

  /**
   * Refresh a single session's data from API
   * Returns: Session (API type) or null if not found
   * @param sessionId - The session ID to refresh
   */
  const refreshSession = useCallback(
    async (sessionId: string): Promise<SessionWithBackground | null> => {
      // Order responses per session: only the latest request may commit, and
      // deletion bumps the generation so an in-flight GET cannot reinsert a
      // removed session or overwrite a newer rename/model state.
      const generations = sessionRefreshGenerationRef.current;
      const generation = (generations.get(sessionId) ?? 0) + 1;
      generations.set(sessionId, generation);
      try {
        const response =
          await apiClient.sessions.getSessionApiSessionsSessionIdGetRaw({
            sessionId,
          });
        // Same double-parse as refreshSessions: keep the background counters
        // the generated SessionStatus mapper would drop.
        const rawPayload: unknown = await response.raw.clone().json();
        const session = await response.value();

        if (generations.get(sessionId) !== generation) {
          return null;
        }

        let sessionWithBackground: SessionWithBackground | null = session;
        if (session?.status) {
          const rawStatus = (rawPayload as Record<string, unknown> | null)
            ?.status;
          sessionWithBackground = {
            ...session,
            status: {
              ...session.status,
              ...readBackgroundCounts(rawStatus),
            },
          };
        }

        if (sessionWithBackground?.status) {
          const existingStatus =
            sessionsRef.current.find((s) => s.sessionId === sessionId)?.status ??
            archivedSessionsRef.current.find((s) => s.sessionId === sessionId)
              ?.status;
          if (existingStatus && !isNewerStatus(sessionWithBackground.status, existingStatus)) {
            // The stream already delivered a newer status; keep it.
            sessionWithBackground = {
              ...sessionWithBackground,
              status: existingStatus,
            };
          }
        }

        const isArchived = Boolean(session?.archived);

        if (isArchived) {
          // Update archived list and ensure it doesn't appear in active list
          setArchivedSessions((current) => {
            const exists = current.some((s) => s.sessionId === sessionId);
            if (!exists) {
              return insertSessionByLastUpdated(current, sessionWithBackground);
            }
            return current.map((s) =>
              s.sessionId === sessionId ? sessionWithBackground : s,
            );
          });
          setSessions((current) =>
            current.filter((s) => s.sessionId !== sessionId),
          );
        } else {
          // Update active list and ensure it doesn't appear in archived list
          const current = sessionsRef.current;
          const exists = current.some((s) => s.sessionId === sessionId);
          const next = !exists
            ? insertSessionByLastUpdated(current, sessionWithBackground)
            : current.map((s) =>
                s.sessionId === sessionId ? sessionWithBackground : s,
              );
          sessionsRef.current = next;
          setSessions(next);
          loadedCountRef.current = next.length;
          setArchivedSessions((current) =>
            current.filter((s) => s.sessionId !== sessionId),
          );
        }

        return sessionWithBackground;
      } catch (err) {
        console.error("Failed to refresh session:", sessionId, err);
        return null;
      }
    },
    [],
  );

  // Every membership mutation (delete/archive/unarchive, single or bulk)
  // bumps the affected sessions' refresh generations, so an in-flight
  // single-session GET issued before the mutation cannot land afterwards
  // and reinsert the session into the list it was just removed from.
  const bumpSessionRefreshGenerations = useCallback((sessionIds: string[]) => {
    const generations = sessionRefreshGenerationRef.current;
    for (const sessionId of sessionIds) {
      generations.set(sessionId, (generations.get(sessionId) ?? 0) + 1);
    }
  }, []);
  /** Active rows removed from the server window shift the pagination cursor. */
  const shrinkServerOffset = useCallback((removed: number) => {
    if (removed > 0) {
      serverOffsetRef.current = Math.max(0, serverOffsetRef.current - removed);
    }
  }, []);

  /**
   * Create a new session
   * Returns: Session (API type)
   * @param workDir - Optional working directory for the session
   * @param createDir - Whether to auto-create directory if it doesn't exist
   * @param thinking - Per-session thinking override; undefined = use global config
   * @param agentName - Name of a discovered agent spec; null/undefined = use default agent
   */
  const createSession = useCallback(
    async (
      workDir?: string,
      createDir?: boolean,
      thinking?: boolean,
      agentName?: string | null,
      model?: string | null,
      yolo?: boolean,
    ): Promise<Session> => {
      beginLoading();
      setError(null);
      try {
        // Use fetch directly to support the work_dir parameter
        const basePath = getApiBaseUrl();
        const body: {
          work_dir?: string;
          create_dir?: boolean;
          thinking?: boolean;
          agent_name?: string;
          model?: string;
          yolo?: boolean;
        } = {};
        if (workDir) {
          body.work_dir = workDir;
        }
        if (createDir) {
          body.create_dir = createDir;
        }
        if (thinking !== undefined) {
          body.thinking = thinking;
        }
        if (agentName) {
          body.agent_name = agentName;
        }
        if (model) {
          body.model = model;
        }
        if (yolo !== undefined) {
          body.yolo = yolo;
        }
        const hasBody = Object.keys(body).length > 0;
        const response = await fetch(`${basePath}/api/sessions/`, {
          method: "POST",
          headers: {
            // No JSON body, no JSON Content-Type: declaring one on a
            // bodyless POST made strict proxies reject the request outright.
            ...(hasBody ? { "Content-Type": "application/json" } : {}),
            ...getAuthHeader(),
          },
          body: hasBody ? JSON.stringify(body) : undefined,
        });

        if (!response.ok) {
          const detail = await readMutationErrorDetail(response);
          if (
            response.status === 404 &&
            detail?.includes("Directory does not exist")
          ) {
            throw new DirectoryNotFoundError(detail);
          }
          throw new Error(detail || "Failed to create session");
        }

        const sessionData = await response.json();
        const session = SessionFromJSON(sessionData);

        // Invalidate any in-flight list refresh whose snapshot predates the
        // new session, then update sessions list (add to beginning).
        listMutationGenerationRef.current += 1;
        // A refresh that started earlier can still land before the bump above
        // with the new session already in its page (the server processed the
        // list request after the create). Dedupe so that interleaving cannot
        // produce two rows for one session.
        const current = sessionsRef.current;
        const next = current.some((s) => s.sessionId === session.sessionId)
          ? current.map((s) =>
              s.sessionId === session.sessionId ? session : s,
            )
          : [session, ...current];
        sessionsRef.current = next;
        setSessions(next);
        loadedCountRef.current = next.length;

        // Select the new session
        setSelectedSessionId(session.sessionId);

        return session;
      } finally {
        endLoading();
      }
    },
    [beginLoading, endLoading],
  );

  /**
   * Delete a session
   */
  const deleteSession = useCallback(
    async (sessionId: string): Promise<boolean> => {
      beginLoading();
      setError(null);

      try {
        await apiClient.sessions.deleteSessionApiSessionsSessionIdDelete({
          sessionId,
        });

        // Both lists. An archived session is not in `sessions`, so filtering
        // only that one left its row in the Archived list until a manual
        // refresh — and, because the id was never found there, the selection
        // branch below moved the reader to sessions[0], an unrelated session.
        // bulkDeleteSessions already does both.
        const currentActive = sessionsRef.current;
        const wasInActiveList = currentActive.some(
          (session) => session.sessionId === sessionId,
        );
        const wasInArchivedList = archivedSessionsRef.current.some(
          (session) => session.sessionId === sessionId,
        );
        const remainingActive = currentActive.filter(
          (session) => session.sessionId !== sessionId,
        );
        // Invalidate in-flight list refreshes on both sides and any in-flight
        // single-session GET for the deleted session.
        listMutationGenerationRef.current += 1;
        archivedMutationGenerationRef.current += 1;
        bumpSessionRefreshGenerations([sessionId]);
        const remainingArchived = archivedSessionsRef.current.filter(
          (session) => session.sessionId !== sessionId,
        );
        // Sync the refs now: render only re-syncs them, and a second deletion
        // resolving in the same batch must not read the pre-delete list.
        archivedSessionsRef.current = remainingArchived;
        sessionsRef.current = remainingActive;
        if (wasInActiveList) {
          shrinkServerOffset(1);
        }
        setArchivedSessions(remainingArchived);
        setSessions((current) =>
          current.filter((session) => session.sessionId !== sessionId),
        );

        // The updater is pure, so StrictMode replay is safe; using it also
        // avoids the selection value captured before the delete await.
        // Active deletion keeps the existing fallback to the first remaining
        // active session; archived-only deletion clears it.
        if (wasInActiveList || wasInArchivedList) {
          setSelectedSessionId((current) =>
            selectionAfterSessionDelete(
              current,
              sessionId,
              remainingActive,
              !wasInActiveList,
            ),
          );
        }

        return true;
      } catch (err) {
        const message =
          err instanceof Error ? err.message : "Failed to delete session";
        setError(message);
        return false;
      } finally {
        endLoading();
      }
    },
    [
      beginLoading,
      endLoading,
      bumpSessionRefreshGenerations,
      shrinkServerOffset,
    ],
  );

  /**
   * Select a session
   */
  const selectSession = useCallback(
    (sessionId: string) => {
      // sessionId selected
      setSelectedSessionId(sessionId);
      if (!sessionId) {
        return;
      }
      if (!sessions.some((s) => s.sessionId === sessionId)) {
        refreshSession(sessionId);
      }
    },
    [refreshSession, sessions],
  );

  /**
   * Get formatted relative time for a session
   */
  const getRelativeTime = useCallback(
    (session: Session): string => formatRelativeTime(session.lastUpdated),
    [],
  );

  /**
   * Upload a file to a session's work_dir
   * Returns: UploadSessionFileResponse with path, filename, and size
   */
  const uploadSessionFile = useCallback(
    async (
      sessionId: string,
      file: File,
    ): Promise<UploadSessionFileResponse> => {
      const response =
        await apiClient.sessions.uploadSessionFileApiSessionsSessionIdFilesPost({
          sessionId,
          file,
        });
      return response;
    },
    [],
  );

  /**
   * List files/directories under a path within the session work_dir
   */
  const listSessionDirectory = useCallback(
    async (sessionId: string, path?: string): Promise<SessionFileEntry[]> => {
      // Note: We don't set global error here since file listing failures
      // are handled locally by the session-files-panel component
      const response =
        await apiClient.sessions.getSessionFileApiSessionsSessionIdFilesPathGetRaw(
          {
            sessionId,
            path: normalizeSessionPath(path),
          },
        );
      if (!isDirectoryResponse(response.raw)) {
        throw new Error("Requested path is not a directory");
      }
      const entries = (await response.value()) as SessionFileEntry[];
      return entries;
    },
    [],
  );

  /**
   * Get a file from a session's work_dir
   * Returns: Blob of the file content
   */
  const getSessionFile = useCallback(
    async (sessionId: string, path: string): Promise<Blob> => {
      const response =
        await apiClient.sessions.getSessionFileApiSessionsSessionIdFilesPathGetRaw(
          {
            sessionId,
            path: normalizeSessionPath(path),
          },
        );
      if (isDirectoryResponse(response.raw)) {
        throw new Error("Requested path is a directory, not a file");
      }
      return await response.raw.blob();
    },
    [],
  );

  /**
   * Get the URL for a session file (for direct access/download)
   */
  const getSessionFileUrl = useCallback(
    (sessionId: string, path: string): string =>
      buildSessionFileUrl(sessionId, path),
    [],
  );

  /**
   * Fetch available work directories from the backend
   */
  const fetchWorkDirs = useCallback(async (): Promise<string[]> => {
    const basePath = getApiBaseUrl();
    const response = await fetch(`${basePath}/api/work-dirs/`, {
      headers: getAuthHeader(),
    });

    if (!response.ok) {
      throw new Error("Failed to fetch work directories");
    }

    return response.json();
  }, []);

  /**
   * Fetch the startup directory from the backend
   */
  const fetchStartupDir = useCallback(async (): Promise<string> => {
    const basePath = getApiBaseUrl();
    const response = await fetch(`${basePath}/api/work-dirs/startup`, {
      headers: getAuthHeader(),
    });

    if (!response.ok) {
      throw new Error("Failed to fetch startup directory");
    }

    return response.json();
  }, []);

  /**
   * Update a session's per-session model override.
   * Returns true on success; false when the backend rejects the change
   * (e.g. 409 while the session is busy generating a response).
   */
  const updateSessionModel = useCallback(
    async (sessionId: string, model: string): Promise<boolean> => {
      try {
        const response = await requestSessionMutation(sessionId, "PATCH", {
          model,
        });

        if (!response.ok) {
          if (response.status === 409) {
            toast.error(i18n.t("toasts:sessionModel.busyTitle"), {
              description: i18n.t("toasts:sessionModel.busyDesc"),
            });
            return false;
          }
          await throwSessionMutationError(
            response,
            "Failed to update session model",
          );
        }

        // Refresh the session so list state picks up the new model override
        await refreshSession(sessionId);
        return true;
      } catch (err) {
        const message =
          err instanceof Error ? err.message : "Failed to update session model";
        console.error("Failed to update session model:", err);
        toast.error(message);
        return false;
      }
    },
    [refreshSession],
  );

  /**
   * Rename a session
   */
  const renameSession = useCallback(
    async (sessionId: string, title: string): Promise<boolean> => {
      try {
        const response = await requestSessionMutation(sessionId, "PATCH", {
          title,
        });

        if (!response.ok) {
          await throwSessionMutationError(response, "Failed to rename session");
        }

        // Refresh the session to get updated data
        await refreshSession(sessionId);
        return true;
      } catch (err) {
        const message =
          err instanceof Error ? err.message : "Failed to rename session";
        console.error("Failed to rename session:", err);
        toast.error(message);
        return false;
      }
    },
    [refreshSession],
  );

  /**
   * Generate title using AI
   * Backend reads messages from wire.jsonl automatically
   */
  const generateTitle = useCallback(
    async (sessionId: string): Promise<string | null> => {
      try {
        const response = await requestSessionMutation(
          sessionId,
          "POST",
          {},
          "/generate-title",
        );

        if (!response.ok) {
          await throwSessionMutationError(response, "Failed to generate title");
        }

        const result: unknown = await response.json();
        // Shape-check the body: a proxy error page or drifted backend could
        // return anything, and an unchecked `result.title` would leak a
        // non-string (or undefined) into state typed as string.
        const title =
          result && typeof result === "object" && "title" in result
            ? (result as { title: unknown }).title
            : undefined;
        if (typeof title !== "string") {
          throw new Error("Generate title returned an unexpected response");
        }
        // Refresh the session to get updated data
        await refreshSession(sessionId);
        return title;
      } catch (err) {
        const message =
          err instanceof Error ? err.message : "Failed to generate title";
        console.error("Failed to generate title:", err);
        toast.error(message);
        return null;
      }
    },
    [refreshSession],
  );

  /**
   * Archive a session
   */
  const archiveSession = useCallback(
    async (sessionId: string): Promise<boolean> => {
      try {
        const response = await requestSessionMutation(sessionId, "PATCH", {
          archived: true,
        });

        if (!response.ok) {
          await throwSessionMutationError(response, "Failed to archive session");
        }

        // Move session from active to archived list. The pure selection
        // updater reads the latest value, so a selection change made while
        // the archive request was in flight is respected.
        const next = sessionsRef.current.filter(
          (session) => session.sessionId !== sessionId,
        );
        listMutationGenerationRef.current += 1;
        archivedMutationGenerationRef.current += 1;
        // An in-flight GET from before the archive must not put the session
        // back into the active list when it lands.
        bumpSessionRefreshGenerations([sessionId]);
        const wasInActiveList = sessionsRef.current.some(
          (session) => session.sessionId === sessionId,
        );
        sessionsRef.current = next;
        if (wasInActiveList) {
          shrinkServerOffset(1);
        }
        setSessions((current) =>
          current.filter((session) => session.sessionId !== sessionId),
        );
        setSelectedSessionId((current) =>
          current === sessionId ? (next[0]?.sessionId ?? "") : current,
        );

        // Refresh archived sessions to get the updated list
        await refreshArchivedSessions();

        return true;
      } catch (err) {
        const message =
          err instanceof Error ? err.message : "Failed to archive session";
        console.error("Failed to archive session:", err);
        toast.error(message);
        return false;
      }
    },
    [
      refreshArchivedSessions,
      bumpSessionRefreshGenerations,
      shrinkServerOffset,
    ],
  );

  /**
   * Unarchive a session
   */
  const unarchiveSession = useCallback(
    async (sessionId: string): Promise<boolean> => {
      try {
        const response = await requestSessionMutation(sessionId, "PATCH", {
          archived: false,
        });

        if (!response.ok) {
          await throwSessionMutationError(
            response,
            "Failed to unarchive session",
          );
        }

        // Remove from archived list and invalidate in-flight refreshes
        listMutationGenerationRef.current += 1;
        archivedMutationGenerationRef.current += 1;
        // An in-flight GET from before the unarchive must not reinsert the
        // session into the archived list when it lands.
        bumpSessionRefreshGenerations([sessionId]);
        const remainingArchived = archivedSessionsRef.current.filter(
          (s) => s.sessionId !== sessionId,
        );
        archivedSessionsRef.current = remainingArchived;
        setArchivedSessions(remainingArchived);

        // Refresh active sessions to get the updated list
        await refreshSessions();

        return true;
      } catch (err) {
        const message =
          err instanceof Error ? err.message : "Failed to unarchive session";
        console.error("Failed to unarchive session:", err);
        toast.error(message);
        return false;
      }
    },
    [refreshSessions, bumpSessionRefreshGenerations],
  );

  /**
   * Bulk archive sessions
   * Returns the number of successfully archived sessions
   */
  const bulkArchiveSessions = useCallback(
    async (sessionIds: string[]): Promise<number> => {
      let successCount = 0;

      // Process in parallel with Promise.allSettled
      const results = await Promise.allSettled(
        sessionIds.map(async (sessionId) => {
          const response = await requestSessionMutation(sessionId, "PATCH", {
            archived: true,
          });
          if (!response.ok) {
            throw new Error("Failed to archive");
          }
          return sessionId;
        }),
      );

      const successfulIds: string[] = [];
      for (const result of results) {
        if (result.status === "fulfilled") {
          successCount++;
          successfulIds.push(result.value);
        }
      }

      // Update state
      if (successfulIds.length > 0) {
        const next = sessionsRef.current.filter(
          (session) => !successfulIds.includes(session.sessionId),
        );
        listMutationGenerationRef.current += 1;
        archivedMutationGenerationRef.current += 1;
        // Same guard as archiveSession, per affected session.
        bumpSessionRefreshGenerations(successfulIds);
        const removedFromActive = sessionsRef.current.filter((session) =>
          successfulIds.includes(session.sessionId),
        ).length;
        sessionsRef.current = next;
        shrinkServerOffset(removedFromActive);
        setSessions((current) =>
          current.filter(
            (session) => !successfulIds.includes(session.sessionId),
          ),
        );
        setSelectedSessionId((current) =>
          successfulIds.includes(current) ? (next[0]?.sessionId ?? "") : current,
        );
        await refreshArchivedSessions();
      }

      // Reject on partial/total failure so callers report the error (toast)
      // and keep multi-select mode instead of silently dropping failures.
      const failedCount = results.length - successCount;
      if (failedCount > 0) {
        throw new Error(
          `Failed to archive ${failedCount} of ${sessionIds.length} sessions`,
        );
      }

      return successCount;
    },
    [
      refreshArchivedSessions,
      bumpSessionRefreshGenerations,
      shrinkServerOffset,
    ],
  );

  /**
   * Bulk unarchive sessions
   * Returns the number of successfully unarchived sessions
   */
  const bulkUnarchiveSessions = useCallback(
    async (sessionIds: string[]): Promise<number> => {
      let successCount = 0;

      const results = await Promise.allSettled(
        sessionIds.map(async (sessionId) => {
          const response = await requestSessionMutation(sessionId, "PATCH", {
            archived: false,
          });
          if (!response.ok) {
            throw new Error("Failed to unarchive");
          }
          return sessionId;
        }),
      );

      const successfulIds: string[] = [];
      for (const result of results) {
        if (result.status === "fulfilled") {
          successCount++;
          successfulIds.push(result.value);
        }
      }

      if (successfulIds.length > 0) {
        listMutationGenerationRef.current += 1;
        archivedMutationGenerationRef.current += 1;
        // Same guard as unarchiveSession, per affected session.
        bumpSessionRefreshGenerations(successfulIds);
        const remainingArchived = archivedSessionsRef.current.filter(
          (s) => !successfulIds.includes(s.sessionId),
        );
        archivedSessionsRef.current = remainingArchived;
        setArchivedSessions(remainingArchived);
        await refreshSessions();
      }

      const failedCount = results.length - successCount;
      if (failedCount > 0) {
        throw new Error(
          `Failed to unarchive ${failedCount} of ${sessionIds.length} sessions`,
        );
      }

      return successCount;
    },
    [refreshSessions, bumpSessionRefreshGenerations],
  );

  /**
   * Bulk delete sessions
   * Returns the number of successfully deleted sessions
   */
  const bulkDeleteSessions = useCallback(
    async (sessionIds: string[]): Promise<number> => {
      let successCount = 0;

      const results = await Promise.allSettled(
        sessionIds.map(async (sessionId) => {
          const response = await requestSessionMutation(sessionId, "DELETE");
          if (!response.ok) {
            throw new Error("Failed to delete");
          }
          return sessionId;
        }),
      );

      const successfulIds: string[] = [];
      for (const result of results) {
        if (result.status === "fulfilled") {
          successCount++;
          successfulIds.push(result.value);
        }
      }

      if (successfulIds.length > 0) {
        const next = sessionsRef.current.filter(
          (session) => !successfulIds.includes(session.sessionId),
        );
        // Pre-delete active ids, snapshotted from the same pre-delete
        // snapshot as `next` and before any dispatch: reading sessionsRef
        // inside the selection updater would race React's evaluation
        // timing (the ref is re-synced to the filtered list once the
        // component re-renders).
        const activeIdsBeforeDelete = new Set(
          sessionsRef.current.map((session) => session.sessionId),
        );
        listMutationGenerationRef.current += 1;
        archivedMutationGenerationRef.current += 1;
        bumpSessionRefreshGenerations(successfulIds);
        const removedFromActive = successfulIds.filter((id) =>
          activeIdsBeforeDelete.has(id),
        ).length;
        sessionsRef.current = next;
        shrinkServerOffset(removedFromActive);
        setSessions((current) =>
          current.filter(
            (session) => !successfulIds.includes(session.sessionId),
          ),
        );
        // Same active-vs-archived semantics as deleteSession: deleting an
        // archived-only selected session clears the selection instead of
        // jumping to an unrelated active session. The pure updater reads
        // the latest selection, not the one captured before the await.
        setSelectedSessionId((current) => {
          if (!successfulIds.includes(current)) {
            return current;
          }
          return selectionAfterSessionDelete(
            current,
            current,
            next,
            !activeIdsBeforeDelete.has(current),
          );
        });
        setArchivedSessions((current) =>
          current.filter((s) => !successfulIds.includes(s.sessionId)),
        );
      }

      const failedCount = results.length - successCount;
      if (failedCount > 0) {
        throw new Error(
          `Failed to delete ${failedCount} of ${sessionIds.length} sessions`,
        );
      }

      return successCount;
    },
    [bumpSessionRefreshGenerations, shrinkServerOffset],
  );

  /**
   * Fork a session at a specific turn index
   * Creates a new session with history up to the specified turn
   */
  const forkSession = useCallback(
    async (sessionId: string, turnIndex: number): Promise<Session> => {
      // Failures reject to the caller (which shows its own toast); setting the
      // global error here too produced two toasts for one failed fork.
      const response = await requestSessionMutation(
        sessionId,
        "POST",
        { turn_index: turnIndex },
        "/fork",
      );

      if (!response.ok) {
        await throwSessionMutationError(response, "Failed to fork session");
      }

      const sessionData = await response.json();
      const session = SessionFromJSON(sessionData);

      // Invalidate in-flight list refreshes, then upsert into sessions list
      listMutationGenerationRef.current += 1;
      const current = sessionsRef.current;
      const next = current.some((s) => s.sessionId === session.sessionId)
        ? current.map((s) =>
            s.sessionId === session.sessionId ? session : s,
          )
        : [session, ...current];
      sessionsRef.current = next;
      setSessions(next);
      loadedCountRef.current = next.length;

      // Auto-select the new session
      setSelectedSessionId(session.sessionId);

      return session;
    },
    [],
  );

  return {
    sessions,
    archivedSessions,
    selectedSessionId,
    isLoading,
    isLoadingArchived,
    error,
    refreshSessions,
    refreshArchivedSessions,
    loadMoreSessions,
    loadMoreArchivedSessions,
    hasMoreSessions,
    hasMoreArchivedSessions,
    isLoadingMore,
    isLoadingMoreArchived,
    searchQuery,
    setSearchQuery,
    refreshSession,
    createSession,
    updateSessionModel,
    deleteSession,
    selectSession,
    applySessionStatus,
    getRelativeTime,
    uploadSessionFile,
    listSessionDirectory,
    getSessionFile,
    getSessionFileUrl,
    fetchWorkDirs,
    fetchStartupDir,
    renameSession,
    generateTitle,
    archiveSession,
    unarchiveSession,
    bulkArchiveSessions,
    bulkUnarchiveSessions,
    bulkDeleteSessions,
    forkSession,
  };
}
