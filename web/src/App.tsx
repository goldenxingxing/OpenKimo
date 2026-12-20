import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ChatStatus } from "ai";
import { useTranslation } from "react-i18next";
import { PromptInputProvider } from "@ai-elements";
import { toast } from "sonner";
import { PanelLeftOpen, PanelLeftClose } from "lucide-react";
import { cn } from "./lib/utils";
import { COMPUTER_AGENT, isComputerUseSession } from "./lib/computer-use";
import { ResizablePanel, ResizablePanelGroup } from "./components/ui/resizable";
import { ChatWorkspaceContainer } from "./features/chat/chat-workspace-container";
import { SessionsSidebar } from "./features/sessions/sessions";
import { ImBridgePage } from "./features/im-bridge/im-bridge-page";
import type { ArchiveState } from "./features/sessions/sessions";
import { CreateSessionDialog } from "./features/sessions/create-session-dialog";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "./components/ui/alert-dialog";
import { Toaster } from "./components/ui/sonner";
import { formatRelativeTime } from "./hooks/utils";
import { useSessions } from "./hooks/useSessions";
import {
  archiveSessionMemory,
  useMemoryEvents,
  useRecentSummaries,
} from "./hooks/useMemory";
import type { MemoryEvent } from "./hooks/useMemory";
import { useTheme } from "./hooks/use-theme";
import { UserFooter } from "./components/user-footer";
import i18n from "./i18n";
import type { SessionStatus } from "./lib/api/models";
import type { PanelSize, PanelImperativeHandle } from "react-resizable-panels";
import { consumeAuthTokenFromUrl, setAuthToken } from "./lib/auth";
import { useAuth } from "./hooks/useAuth";
import { LoginPage } from "./features/auth/login-page";
import { AdminPage } from "./features/admin/admin-page";
import { useSessionAttention } from "./hooks/useSessionAttention";
import { useQueueStore } from "./features/chat/queue-store";
import { BrandingProvider, useBranding } from "./hooks/useBranding";

/**
 * Get session ID from URL search params
 */
function getSessionIdFromUrl(): string | null {
  const params = new URLSearchParams(window.location.search);
  return params.get("session");
}

/**
 * Update URL with session ID without triggering page reload
 */
function updateUrlWithSession(sessionId: string | null): void {
  const url = new URL(window.location.href);
  if (sessionId) {
    url.searchParams.set("session", sessionId);
  } else {
    url.searchParams.delete("session");
  }
  window.history.replaceState({}, "", url.toString());
}

const SIDEBAR_COLLAPSED_SIZE = 48;
const SIDEBAR_MIN_SIZE = 200;
const SIDEBAR_DEFAULT_SIZE = 260;
const SIDEBAR_ANIMATION_MS = 250;

function App() {
  // Initialize theme on app startup
  useTheme();
  const { t } = useTranslation(["toasts", "common", "sessions"]);

  // Branding context
  const { config: brandingConfig } = useBranding();
  const collapsedLogoSrc = brandingConfig?.logo ?? "/logo.png";
  const collapsedLogoUrl = brandingConfig?.logo_url ?? "https://www.kimo.com/code";

  // Consume a ?token= deep-link credential during the first render, strictly
  // before any effect can run: useAuth issues its initial getMe() from a
  // mount effect, and the token must already be in localStorage by then.
  // Relying on the getAuthHeader() URL fallback or on effect registration
  // order would race that first /me. The lazy initializer runs once per
  // mount and is idempotent (consumeAuthTokenFromUrl strips the param), so
  // StrictMode's double render is harmless.
  useState(() => {
    const token = consumeAuthTokenFromUrl();
    if (token) {
      setAuthToken(token);
    }
  });

  // Auth state
  const { currentUser, isLoading: isAuthLoading, isAdmin, login, logout } = useAuth();

  // Route: /admin or /admin/ -> render admin panel
  // biome-ignore lint/performance/useTopLevelRegex: inline regex is fine here; this hook runs rarely
  const isAdminRoute = window.location.pathname.replace(/\/$/, "") === "/admin";

  // Keep the redirect out of the render phase: a side effect during render can
  // fire more than once under StrictMode.
  useEffect(() => {
    if (isAdminRoute && currentUser && !isAdmin) {
      window.location.replace("/");
    }
  }, [isAdminRoute, currentUser, isAdmin]);

  // Handle logout
  const handleLogout = useCallback(async () => {
    try {
      await logout();
    } catch {
      // ignore errors, state is cleared anyway
    }
  }, [logout]);

  const sidebarElementRef = useRef<HTMLDivElement | null>(null);
  const sidebarPanelRef = useRef<PanelImperativeHandle | null>(null);
  const sessionsHook = useSessions();
  const [isMobileSidebarOpen, setIsMobileSidebarOpen] = useState(false);
  const [isDesktop, setIsDesktop] = useState(() => {
    if (typeof window === "undefined") {
      return true;
    }
    return window.matchMedia("(min-width: 1024px)").matches;
  });

  const {
    sessions,
    archivedSessions,
    selectedSessionId,
    createSession,
    deleteSession,
    selectSession,
    uploadSessionFile,
    getSessionFile,
    getSessionFileUrl,
    listSessionDirectory,
    refreshSession,
    refreshSessions,
    refreshArchivedSessions,
    loadMoreSessions,
    loadMoreArchivedSessions,
    hasMoreSessions,
    hasMoreArchivedSessions,
    isLoadingMore,
    isLoadingMoreArchived,
    isLoadingArchived,
    searchQuery,
    setSearchQuery,
    applySessionStatus,
    fetchWorkDirs,
    fetchStartupDir,
    renameSession,
    generateTitle,
    updateSessionModel,
    archiveSession,
    unarchiveSession,
    bulkArchiveSessions,
    bulkUnarchiveSessions,
    bulkDeleteSessions,
    forkSession,
    error: sessionsError,
  } = sessionsHook;

  const currentSession = useMemo(
    () =>
      sessions.find((session) => session.sessionId === selectedSessionId) ??
      archivedSessions.find((session) => session.sessionId === selectedSessionId),
    [sessions, archivedSessions, selectedSessionId],
  );

  const sessionTitleOf = useCallback(
    (sessionId: string) => sessions.find((session) => session.sessionId === sessionId)?.title,
    [sessions],
  );
  const sessionsNeedingAttention = useSessionAttention(
    selectedSessionId,
    sessionTitleOf,
    currentUser !== null,
  );

  const [streamStatus, setStreamStatus] = useState<ChatStatus>("ready");

  // Staged model selection for the draft composer (no session yet); sent
  // along when the session is created.
  const [draftModel, setDraftModel] = useState<string | null>(null);

  // Create session dialog state (lifted to App for unified access)
  const [showCreateDialog, setShowCreateDialog] = useState(false);

  // Auto-open create dialog or create session directly from URL params
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const action = params.get("action");
    if (action === "create") {
      setShowCreateDialog(true);
    } else if (action === "create-in-dir") {
      const workDir = params.get("workDir");
      if (workDir) {
        createSession(workDir).catch(() => {
          // Errors are already handled globally via sessionsError → toast
        });
      }
    } else {
      return;
    }
    params.delete("action");
    params.delete("workDir");
    const url = new URL(window.location.href);
    url.search = params.toString();
    window.history.replaceState({}, "", url.toString());
  }, [createSession]);

  const handleOpenCreateDialog = useCallback(() => {
    setShowCreateDialog(true);
    setIsMobileSidebarOpen(false);
  }, []);

  const handleOpenMobileSidebar = useCallback(() => {
    setIsMobileSidebarOpen(true);
  }, []);

  const handleCloseMobileSidebar = useCallback(() => {
    setIsMobileSidebarOpen(false);
  }, []);

  // The mobile sidebar is a modal dialog: Escape closes it, initial focus
  // lands inside the drawer, and Tab/Shift+Tab cycle within it. Plain DOM
  // APIs keep this dependency-free; the DOM structure stays as-is.
  const mobileSidebarDialogRef = useRef<HTMLDivElement | null>(null);
  const mobileSidebarPanelRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    if (!isMobileSidebarOpen) {
      return;
    }
    const dialog = mobileSidebarDialogRef.current;
    const panel = mobileSidebarPanelRef.current;
    if (!(dialog && panel)) {
      return;
    }
    const FOCUSABLE_SELECTOR =
      'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [href], [tabindex]:not([tabindex="-1"])';
    const focusablesIn = (root: HTMLElement) =>
      Array.from(root.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR));
    const restoreFocusTo =
      document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
    const initialTargets = focusablesIn(panel);
    (initialTargets[0] ?? panel).focus();
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        handleCloseMobileSidebar();
        return;
      }
      if (event.key !== "Tab") {
        return;
      }
      const targets = focusablesIn(dialog);
      if (targets.length === 0) {
        event.preventDefault();
        return;
      }
      const first = targets[0];
      const last = targets[targets.length - 1];
      const active = document.activeElement;
      const focusIsOutside =
        !((active instanceof HTMLElement) && dialog.contains(active));
      if (event.shiftKey) {
        if (focusIsOutside || active === first) {
          event.preventDefault();
          last.focus();
        }
      } else if (focusIsOutside || active === last) {
        event.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("keydown", handleKeyDown);
      restoreFocusTo?.focus();
    };
  }, [isMobileSidebarOpen, handleCloseMobileSidebar]);

  // Sidebar state
  const [isSidebarCollapsed, setIsSidebarCollapsed] = useState(false);
  const [isSidebarAnimating, setIsSidebarAnimating] = useState(false);
  // Kept in a ref instead of an effect on isSidebarAnimating: a second
  // collapse/expand inside the 250 ms window does not change the boolean,
  // so an effect-based timer would not restart and would end the new
  // animation early. Restarting the timer here gives each toggle the full
  // animation window.
  const sidebarAnimationTimerRef = useRef<number | null>(null);
  const startSidebarAnimation = useCallback(() => {
    if (sidebarAnimationTimerRef.current !== null) {
      window.clearTimeout(sidebarAnimationTimerRef.current);
    }
    setIsSidebarAnimating(true);
    sidebarAnimationTimerRef.current = window.setTimeout(() => {
      sidebarAnimationTimerRef.current = null;
      setIsSidebarAnimating(false);
    }, SIDEBAR_ANIMATION_MS);
  }, []);
  const handleCollapseSidebar = useCallback(() => {
    startSidebarAnimation();
    sidebarPanelRef.current?.collapse();
  }, [startSidebarAnimation]);
  const handleExpandSidebar = useCallback(() => {
    startSidebarAnimation();
    sidebarPanelRef.current?.expand();
  }, [startSidebarAnimation]);
  const handleSidebarResize = useCallback((panelSize: PanelSize) => {
    const collapsed = panelSize.inPixels <= SIDEBAR_COLLAPSED_SIZE + 1;
    setIsSidebarCollapsed((prev) => (prev === collapsed ? prev : collapsed));
  }, []);

  useEffect(() => {
    return () => {
      if (sidebarAnimationTimerRef.current !== null) {
        window.clearTimeout(sidebarAnimationTimerRef.current);
      }
    };
  }, []);

  useEffect(() => {
    const current = sidebarPanelRef.current;
    if (!current) {
      return;
    }
    setIsSidebarCollapsed(current.isCollapsed());
  }, []);

  useEffect(() => {
    const element = sidebarElementRef.current;
    if (!element) {
      return;
    }
    if (isSidebarAnimating) {
      element.style.transition = `flex-basis ${SIDEBAR_ANIMATION_MS}ms ease-in-out`;
      return;
    }
    element.style.transition = "";
  }, [isSidebarAnimating]);

  // Track layout breakpoint and close mobile sidebar when switching to desktop
  useEffect(() => {
    const mediaQuery = window.matchMedia("(min-width: 1024px)");
    const handleChange = () => {
      const matches = mediaQuery.matches;
      setIsDesktop(matches);
      if (matches) setIsMobileSidebarOpen(false);
    };
    handleChange();
    mediaQuery.addEventListener("change", handleChange);
    return () => mediaQuery.removeEventListener("change", handleChange);
  }, []);

  // Track if we've restored session from URL
  const hasRestoredFromUrlRef = useRef(false);

  // Eagerly restore session from URL - don't wait for session list to load
  // This allows session content to load in parallel with the session list
  useEffect(() => {
    if (hasRestoredFromUrlRef.current) {
      return;
    }

    const urlSessionId = getSessionIdFromUrl();
    if (urlSessionId) {
      selectSession(urlSessionId);
    }
    hasRestoredFromUrlRef.current = true;
  }, [selectSession]);

  // Sessions opened from outside the current work dir's list (e.g. the IM
  // bridge's "view conversation" jump) are not members of `sessions`, so the
  // existence check below would clear them on the next list refresh. Keep the
  // externally opened ids in sessionStorage so the check skips them (and so a
  // reload with ?session= keeps working).
  const isExternallyOpened = useCallback((sessionId: string) => {
    try {
      const ids = JSON.parse(
        window.sessionStorage.getItem("kimo_external_sessions") ?? "[]",
      );
      return Array.isArray(ids) && ids.includes(sessionId);
    } catch {
      return false;
    }
  }, []);

  const markExternallyOpened = useCallback((sessionId: string) => {
    try {
      const ids = JSON.parse(
        window.sessionStorage.getItem("kimo_external_sessions") ?? "[]",
      );
      if (Array.isArray(ids) && !ids.includes(sessionId)) {
        ids.push(sessionId);
        window.sessionStorage.setItem("kimo_external_sessions", JSON.stringify(ids));
      }
    } catch {
      // sessionStorage unavailable (private mode etc.) — the jump still works,
      // only the reload-survival is lost.
    }
  }, []);

  // Validate session exists once session list loads, clear URL if not found
  useEffect(() => {
    if (sessions.length === 0 || !selectedSessionId) {
      return;
    }

    if (isExternallyOpened(selectedSessionId)) {
      return;
    }

    // Archived sessions load asynchronously and paginated just like the
    // active list: while that list is still loading, or has unloaded pages,
    // a missing id proves nothing — a valid archived deep link would be
    // wiped. Mirror the hasMoreSessions guard for the archived list.
    if (
      searchQuery.trim() ||
      hasMoreSessions ||
      isLoadingArchived ||
      hasMoreArchivedSessions
    ) {
      return;
    }

    const sessionExists =
      sessions.some((s) => s.sessionId === selectedSessionId) ||
      archivedSessions.some((s) => s.sessionId === selectedSessionId);
    if (!sessionExists) {
      updateUrlWithSession(null);
      selectSession("");
    }
  }, [
    sessions,
    archivedSessions,
    selectedSessionId,
    selectSession,
    hasMoreSessions,
    hasMoreArchivedSessions,
    isLoadingArchived,
    searchQuery,
    isExternallyOpened,
  ]);

  // Update URL when selected session changes. This effect needs its own
  // first-run ref: the restore effect above runs first within the same mount
  // commit and sets hasRestoredFromUrlRef before this effect's first run, so
  // sharing that ref would let this effect fire with the still-empty
  // selection and strip ?session= from the address bar on mount.
  const hasSyncedUrlRef = useRef(false);
  useEffect(() => {
    // Skip only this effect's own first run.
    if (!hasSyncedUrlRef.current) {
      hasSyncedUrlRef.current = true;
      return;
    }
    updateUrlWithSession(selectedSessionId || null);
  }, [selectedSessionId]);

  // Show toast notifications for errors
  useEffect(() => {
    if (sessionsError) {
      toast.error(t("toasts:session.errorTitle"), {
        description: sessionsError,
      });
    }
  }, [sessionsError, t]);

  const handleStreamStatusChange = useCallback((nextStatus: ChatStatus) => {
    setStreamStatus(nextStatus);
  }, []);

  const handleSessionStatus = useCallback(
    (status: SessionStatus) => {
      applySessionStatus(status);

      if (status.state !== "idle") {
        return;
      }

      const reason = status.reason ?? "";

      if (reason === "config_update") {
        window.dispatchEvent(new Event("kimo:config-update"));
      }

      if (!reason.startsWith("prompt_")) {
        return;
      }

      refreshSession(status.sessionId);
    },
    [applySessionStatus, refreshSession],
  );

  const handleCreateSession = useCallback(
    async (
      workDir: string,
      createDir?: boolean,
      thinking?: boolean,
      agentName?: string | null,
    ) => {
      await createSession(workDir, createDir, thinking, agentName, draftModel);
      setDraftModel(null);
    },
    [createSession, draftModel],
  );

  const handleCreateSessionInDir = useCallback(
    async (workDir: string) => {
      await createSession(workDir);
    },
    [createSession],
  );

  const handleDeleteSession = useCallback(
    async (sessionId: string): Promise<boolean> => {
      const deleted = await deleteSession(sessionId);
      // Nothing can be sent to it any more, so its queue should not outlive it.
      // A rejected delete (busy session) leaves the session alive: dropping its
      // queue then would throw away messages the user can still see.
      if (deleted) {
        useQueueStore.getState().forgetSessionQueue(sessionId);
      }
      return deleted;
    },
    [deleteSession],
  );

  const [showImBridge, setShowImBridge] = useState(false);

  const handleSelectSession = useCallback(
    (sessionId: string) => {
      selectSession(sessionId);
      setShowImBridge(false);
      setIsMobileSidebarOpen(false);
    },
    [selectSession],
  );

  // The IM bridge's "view conversation" opens a session that lives in the IM
  // workspace, not the current work dir — mark it so the list-refresh
  // validation does not clear it.
  const handleOpenImSession = useCallback(
    (sessionId: string) => {
      markExternallyOpened(sessionId);
      handleSelectSession(sessionId);
    },
    [markExternallyOpened, handleSelectSession],
  );

  const handleOpenImBridge = useCallback(() => {
    setShowImBridge(true);
    setIsMobileSidebarOpen(false);
  }, []);

  const handleRefreshSessions = useCallback(async () => {
    await refreshSessions();
  }, [refreshSessions]);

  const handleSearchQueryChange = useCallback(
    (query: string) => {
      setSearchQuery(query);
    },
    [setSearchQuery],
  );

  // ----- memory archive state -----

  const { items: recentSummaries, refresh: refreshRecentSummaries } =
    useRecentSummaries(200);

  // session_id -> max(created_at) (unix seconds)
  const lastArchivedBySession = useMemo(() => {
    const map = new Map<string, number>();
    for (const s of recentSummaries) {
      const prev = map.get(s.session_id);
      if (prev === undefined || s.created_at > prev) {
        map.set(s.session_id, s.created_at);
      }
    }
    return map;
  }, [recentSummaries]);

  const [archiveInFlight, setArchiveInFlight] = useState<Set<string>>(
    () => new Set(),
  );
  const [archiveErrors, setArchiveErrors] = useState<Map<string, string>>(
    () => new Map(),
  );
  // session_id -> startedAt (ms epoch); for the 90s safety timeout
  const archiveStartedAtRef = useRef<Map<string, number>>(new Map());

  // SSE: completion / failure events from background archive jobs
  const memoryEventHandler = useCallback(
    (event: MemoryEvent) => {
      const sessionId = event.session_id;
      // Membership in the started-at ref marks an archive this client
      // launched; Map.delete returns that membership atomically, outside any
      // setState updater. Events from other tabs sharing the SSE bus, or
      // late events arriving after the 90s timeout already resolved the
      // session, must not raise toasts or overwrite the local error map.
      const startedHere = archiveStartedAtRef.current.delete(sessionId);
      if (event.type === "archive.completed") {
        // Refetch summaries for every completion — another tab's archive
        // should still surface in the sidebar dot.
        refreshRecentSummaries();
      }
      if (!startedHere) return;
      setArchiveInFlight((prev) => {
        if (!prev.has(sessionId)) return prev;
        const next = new Set(prev);
        next.delete(sessionId);
        return next;
      });
      if (event.type === "archive.completed") {
        setArchiveErrors((prev) => {
          if (!prev.has(sessionId)) return prev;
          const next = new Map(prev);
          next.delete(sessionId);
          return next;
        });
        toast.success(t("toasts:memory.savedTitle"));
      } else {
        const message = event.error || t("toasts:memory.fallbackError");
        setArchiveErrors((prev) => new Map(prev).set(sessionId, message));
        toast.error(message);
      }
    },
    [refreshRecentSummaries, t],
  );
  useMemoryEvents(memoryEventHandler);

  // Periodic refresh so auto-archives (compaction / session_end, which run in
  // the worker process and don't push to the gateway's SSE bus) surface in
  // the sidebar dot without a page reload.
  useEffect(() => {
    const interval = window.setInterval(() => {
      refreshRecentSummaries();
    }, 60_000);
    const onVisibility = () => {
      if (document.visibilityState === "visible") {
        refreshRecentSummaries();
      }
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      window.clearInterval(interval);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [refreshRecentSummaries]);

  // Safety: if an SSE event never arrives (server crash, lost stream), drop
  // the session out of in-flight after 90s and mark it failed.
  useEffect(() => {
    const interval = window.setInterval(() => {
      const now = Date.now();
      const stuck: string[] = [];
      for (const [sid, startedAt] of archiveStartedAtRef.current) {
        if (now - startedAt > 90_000) {
          stuck.push(sid);
        }
      }
      if (stuck.length === 0) return;
      for (const sid of stuck) archiveStartedAtRef.current.delete(sid);
      setArchiveInFlight((prev) => {
        let changed = false;
        const next = new Set(prev);
        for (const sid of stuck) {
          if (next.delete(sid)) changed = true;
        }
        return changed ? next : prev;
      });
      setArchiveErrors((prev) => {
        const next = new Map(prev);
        for (const sid of stuck) {
          next.set(sid, i18n.t("toasts:memory.timedOut"));
        }
        return next;
      });
    }, 15_000);
    return () => window.clearInterval(interval);
  }, []);

  const deriveArchiveState = useCallback(
    (sessionId: string, lastUpdated: Date): ArchiveState => {
      if (archiveInFlight.has(sessionId)) return "in_progress";
      if (archiveErrors.has(sessionId)) return "red";
      const archived = lastArchivedBySession.get(sessionId);
      if (archived === undefined) return "gray";
      if (lastUpdated.getTime() / 1000 > archived + 2) return "yellow";
      return "green";
    },
    [archiveInFlight, archiveErrors, lastArchivedBySession],
  );

  // Transform Session[] to SessionSummary[] for sidebar
  const sessionSummaries = useMemo(
    () =>
      sessions.map((session) => ({
        id: session.sessionId,
        title: session.title ?? t("sessions:untitled"),
        updatedAt: formatRelativeTime(session.lastUpdated),
        workDir: session.workDir,
        lastUpdated: session.lastUpdated,
        archiveState: deriveArchiveState(session.sessionId, session.lastUpdated),
        archiveError: archiveErrors.get(session.sessionId),
        needsAttention: sessionsNeedingAttention.includes(session.sessionId),
        backgroundTasks: session.status?.background_tasks ?? 0,
        backgroundInterrupted: session.status?.background_interrupted ?? 0,
        isBusy: session.status?.state === "busy",
        agentName: session.agentName,
      })),
    [sessions, deriveArchiveState, archiveErrors, sessionsNeedingAttention, t],
  );

  const [confirmNewComputer, setConfirmNewComputer] = useState(false);
  const toastComputerBusy = useCallback(() => {
    toast.info(t("toasts:computerUse.busyTitle"), {
      description: t("toasts:computerUse.busyDesc"),
    });
  }, [t]);

  const requestNewComputerOperation = useCallback(() => {
    // Don't ask "start a new run?" for something that cannot happen: the old
    // session cannot be deleted while it runs, so confirming would only leave an
    // unreachable session behind.
    if (sessions.find((s) => isComputerUseSession(s))?.status?.state === "busy") {
      toastComputerBusy();
      return;
    }
    setConfirmNewComputer(true);
  }, [sessions, toastComputerBusy]);

  // One computer-use session at a time: start a fresh one, then drop the previous.
  // Creating first means a failed create leaves the old session intact.
  // The ref is the in-flight guard: `sessions` does not update until the POST
  // resolves, so a double click (or header + sidebar together) would otherwise
  // create two sessions — and the list only ever shows the first one.
  const creatingComputerRef = useRef(false);

  const startComputerSession = useCallback(async () => {
    // No yolo: the session-level approval policy stays with the backend and the
    // [computer] config. Forcing it here short-circuits `Approval.request`,
    // which silently turned `require_approval` into a no-op for the tools that
    // click and type on the real desktop (and auto-approved Shell/WriteFile).
    const created = await createSession(undefined, undefined, undefined, COMPUTER_AGENT);
    markExternallyOpened(created.sessionId);
    return created;
  }, [createSession, markExternallyOpened]);

  const handleNewComputerOperation = useCallback(async () => {
    const previous = sessions.find((s) => isComputerUseSession(s));
    setConfirmNewComputer(false);
    // Deleting a busy session is rejected server-side, which would leave the old
    // one alive where the list cannot reach it (the row only ever shows the
    // first). Guard here, not in each button: the sidebar row and the header
    // both come through this handler.
    if (previous?.status?.state === "busy") {
      toastComputerBusy();
      return;
    }
    if (creatingComputerRef.current) {
      return;
    }
    creatingComputerRef.current = true;
    try {
      const created = await startComputerSession();
      if (previous && previous.sessionId !== created.sessionId) {
        // Through the wrapper: it also drops the session's queued prompts, and
        // it reports a rejected delete — swallowing that left the old session
        // orphaned in the reserved workspace.
        const deleted = await handleDeleteSession(previous.sessionId);
        if (!deleted) {
          // deleteSession already surfaced the server's reason through the
          // global session error toast; a second toast here just duplicated it.
          console.error(
            "Previous computer-use session could not be deleted:",
            previous.sessionId,
          );
        }
      }
      // The list snapshot the delete fallback uses predates this session, so
      // select it explicitly instead of letting the fallback pick a neighbour.
      handleSelectSession(created.sessionId);
    } catch (error) {
      // createSession already surfaced this through the global session error
      // toast; keep the stack trace instead of stacking a second toast.
      console.error("Failed to start a computer-use session:", error);
    } finally {
      creatingComputerRef.current = false;
    }
  }, [handleDeleteSession, handleSelectSession, sessions, startComputerSession, toastComputerBusy]);

  // The computer-use session is the only place the desktop tools are offered.
  // Reuse the existing session so the entry behaves like a workspace.
  const handleOpenComputerUse = useCallback(async () => {
    if (creatingComputerRef.current) {
      return;
    }
    const existing = sessions.find((s) => isComputerUseSession(s));
    if (existing) {
      markExternallyOpened(existing.sessionId);
      handleSelectSession(existing.sessionId);
      return;
    }
    creatingComputerRef.current = true;
    try {
      const created = await startComputerSession();
      // Selecting is also what closes the mobile drawer: without it the new
      // session was created and selected behind a still-open drawer.
      handleSelectSession(created.sessionId);
    } catch (error) {
      // Already surfaced by the global session error toast (createSession sets
      // it); only keep the stack trace.
      console.error("Failed to open the computer-use session:", error);
    } finally {
      creatingComputerRef.current = false;
    }
  }, [handleSelectSession, markExternallyOpened, sessions, startComputerSession]);

  // The computer-use session gets its own row under the computer-use entry, so it
  // stays out of the normal chat list.
  const computerSessionSummary = useMemo(
    () => sessionSummaries.find((s) => isComputerUseSession(s)) ?? null,
    [sessionSummaries],
  );
  const chatSessionSummaries = useMemo(
    () => sessionSummaries.filter((s) => !isComputerUseSession(s)),
    [sessionSummaries],
  );

  // Transform archived Session[] to SessionSummary[] for sidebar
  const archivedSessionSummaries = useMemo(
    () =>
      archivedSessions.map((session) => ({
        id: session.sessionId,
        title: session.title ?? t("sessions:untitled"),
        updatedAt: formatRelativeTime(session.lastUpdated),
        workDir: session.workDir,
        lastUpdated: session.lastUpdated,
        archiveState: deriveArchiveState(session.sessionId, session.lastUpdated),
        archiveError: archiveErrors.get(session.sessionId),
      })),
    [archivedSessions, deriveArchiveState, archiveErrors, t],
  );

  const handleForkSession = useCallback(
    async (sessionId: string, turnIndex: number) => {
      await forkSession(sessionId, turnIndex);
    },
    [forkSession],
  );

  const handleRecordSessionMemory = useCallback(async (sessionId: string) => {
    // Membership in the started-at ref marks an archive this client launched
    // and has not yet resolved. Re-entering for the same session would start
    // a second archive job and overwrite the first job's timestamp, so the
    // first completion event would be dropped as "not started here".
    if (archiveStartedAtRef.current.has(sessionId)) {
      return;
    }
    setArchiveErrors((prev) => {
      if (!prev.has(sessionId)) return prev;
      const next = new Map(prev);
      next.delete(sessionId);
      return next;
    });
    setArchiveInFlight((prev) => new Set(prev).add(sessionId));
    archiveStartedAtRef.current.set(sessionId, Date.now());
    try {
      await archiveSessionMemory(sessionId);
      toast(t("toasts:memory.recordingInBackground"));
    } catch (e) {
      const message =
        e instanceof Error ? e.message : t("toasts:memory.startFallbackError");
      setArchiveInFlight((prev) => {
        if (!prev.has(sessionId)) return prev;
        const next = new Set(prev);
        next.delete(sessionId);
        return next;
      });
      archiveStartedAtRef.current.delete(sessionId);
      setArchiveErrors((prev) => new Map(prev).set(sessionId, message));
      toast.error(message);
    }
  }, [t]);

  // Auth gates: loading, unauthenticated, admin route
  if (isAuthLoading && !currentUser) {
    return (
      <div className="flex h-[100dvh] items-center justify-center bg-background text-muted-foreground text-sm">
        {t("common:states.loading")}
      </div>
    );
  }

  if (!currentUser) {
    return (
      <>
        <LoginPage onLogin={login} />
        <Toaster position="top-right" richColors />
      </>
    );
  }

  if (isAdminRoute) {
    if (!isAdmin) {
      // The redirect runs in the effect above; render nothing in the meantime.
      return null;
    }
    return (
      <>
        <AdminPage currentUser={currentUser} />
        <Toaster position="top-right" richColors />
      </>
    );
  }

  const renderChatPanel = () =>
    showImBridge ? (
      <ImBridgePage
        onClose={() => setShowImBridge(false)}
        onOpenSession={handleOpenImSession}
      />
    ) : (
      <ChatWorkspaceContainer
      selectedSessionId={selectedSessionId}
      currentSession={currentSession}
      sessionDescription={currentSession?.title}
      onSessionStatus={handleSessionStatus}
      onStreamStatusChange={handleStreamStatusChange}
      uploadSessionFile={uploadSessionFile}
      onListSessionDirectory={listSessionDirectory}
      onGetSessionFileUrl={getSessionFileUrl}
      onGetSessionFile={getSessionFile}
      onOpenCreateDialog={handleOpenCreateDialog}
      onOpenSidebar={handleOpenMobileSidebar}
      generateTitle={generateTitle}
      onRenameSession={renameSession}
      onNewComputerOperation={requestNewComputerOperation}
      onForkSession={handleForkSession}
      onSelectSessionModel={updateSessionModel}
      draftModel={draftModel}
      onDraftModelChange={setDraftModel}
      />
    );

  return (
    <PromptInputProvider draftKey={selectedSessionId}>
      <div className="box-border flex h-[100dvh] flex-col bg-background text-foreground px-[calc(0.75rem+var(--safe-left))] pr-[calc(0.75rem+var(--safe-right))] pt-[calc(0.75rem+var(--safe-top))] pb-1 lg:pb-[calc(0.75rem+var(--safe-bottom))] max-lg:h-[100svh] max-lg:overflow-hidden">
        <div className="mx-auto flex h-full min-h-0 w-full flex-1 flex-col gap-2 max-w-none">
          {isDesktop ? (
            <ResizablePanelGroup
              orientation="horizontal"
              className="min-h-0 flex-1 overflow-hidden"
            >
              {/* Sidebar */}
              <ResizablePanel
                id="sessions"
                collapsible
                collapsedSize={SIDEBAR_COLLAPSED_SIZE}
                defaultSize={SIDEBAR_DEFAULT_SIZE}
                minSize={SIDEBAR_MIN_SIZE}
                elementRef={sidebarElementRef}
                panelRef={sidebarPanelRef}
                onResize={handleSidebarResize}
                className={cn("relative min-h-0 border-r pl-0.5 pr-2 overflow-hidden")}
              >
                {/* Collapsed sidebar - vertical strip with logo and expand button */}
                <div
                  className={cn(
                    "absolute inset-0 flex h-full flex-col items-center py-3 transition-all duration-200 ease-in-out",
                    isSidebarCollapsed
                      ? "opacity-100 translate-x-0"
                      : "opacity-0 -translate-x-2 pointer-events-none select-none",
                  )}
                >
                  <a
                    href={collapsedLogoUrl}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="hover:opacity-80 transition-opacity"
                  >
                    <img
                      src={collapsedLogoSrc}
                      alt={t("common:logo")}
                      width={24}
                      height={24}
                      className="size-6"
                    />
                  </a>
                  <button
                    type="button"
                    aria-label={t("common:sidebar.expand")}
                    className="mt-auto mb-1 inline-flex h-8 w-8 cursor-pointer items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-secondary/50 hover:text-foreground"
                    onClick={handleExpandSidebar}
                  >
                    <PanelLeftOpen className="size-4" />
                  </button>
                </div>
                {/* Expanded sidebar */}
                <div
                  className={cn(
                    "absolute inset-0 flex h-full min-h-0 flex-col gap-3 transition-all duration-200 ease-in-out",
                    isSidebarCollapsed
                      ? "opacity-0 translate-x-2 pointer-events-none select-none"
                      : "opacity-100 translate-x-0",
                  )}
                >
                  <SessionsSidebar
                    onDeleteSession={handleDeleteSession}
                    onSelectSession={handleSelectSession}
                    onRenameSession={renameSession}
                    onArchiveSession={archiveSession}
                    onUnarchiveSession={unarchiveSession}
                    onRecordSessionMemory={handleRecordSessionMemory}
                    onBulkArchiveSessions={bulkArchiveSessions}
                    onBulkUnarchiveSessions={bulkUnarchiveSessions}
                    onBulkDeleteSessions={bulkDeleteSessions}
                    onRefreshSessions={handleRefreshSessions}
                    onRefreshArchivedSessions={refreshArchivedSessions}
                    onLoadMoreSessions={loadMoreSessions}
                    onLoadMoreArchivedSessions={loadMoreArchivedSessions}
                    onOpenCreateDialog={handleOpenCreateDialog}
                    onCreateSessionInDir={handleCreateSessionInDir}
                    onOpenComputerUse={handleOpenComputerUse}
                    computerSession={computerSessionSummary}
                    onNewComputerOperation={requestNewComputerOperation}
                    onOpenImBridge={handleOpenImBridge}
                    streamStatus={streamStatus}
                    selectedSessionId={selectedSessionId}
                    sessions={chatSessionSummaries}
                    archivedSessions={archivedSessionSummaries}
                    hasMoreSessions={hasMoreSessions}
                    hasMoreArchivedSessions={hasMoreArchivedSessions}
                    isLoadingMore={isLoadingMore}
                    isLoadingMoreArchived={isLoadingMoreArchived}
                    isLoadingArchived={isLoadingArchived}
                    searchQuery={searchQuery}
                    onSearchQueryChange={handleSearchQueryChange}
                  />
                  <UserFooter
                    username={currentUser.username}
                    isAdmin={isAdmin}
                    showSignOut={currentUser.auth_mode !== "local"}
                    onLogout={handleLogout}
                    className="mt-auto flex flex-col gap-1 pl-2 pb-2 pr-2"
                    userRowClassName="flex items-center gap-1 min-w-0 px-1 py-1 rounded-md"
                    controlsRowClassName="flex items-center justify-between"
                    trailingControl={
                      <button
                        type="button"
                        aria-label={t("common:sidebar.collapse")}
                        className="inline-flex h-8 w-8 cursor-pointer items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-secondary/50 hover:text-foreground"
                        onClick={handleCollapseSidebar}
                      >
                        <PanelLeftClose className="size-4" />
                      </button>
                    }
                  />
                </div>
              </ResizablePanel>

              {/* Main Chat Area */}
              <ResizablePanel id="chat" className="relative min-h-0 flex justify-center flex-1">
                {renderChatPanel()}
              </ResizablePanel>
            </ResizablePanelGroup>
          ) : (
            <div className="flex min-h-0 flex-1 flex-col">
              {renderChatPanel()}
            </div>
          )}
        </div>
      </div>

      {/* Toast notifications */}
      <Toaster position="top-right" richColors />

      {/* Create Session Dialog - unified for sidebar button and keyboard shortcut */}
      <CreateSessionDialog
        open={showCreateDialog}
        onOpenChange={setShowCreateDialog}
        onConfirm={handleCreateSession}
        fetchWorkDirs={fetchWorkDirs}
        fetchStartupDir={fetchStartupDir}
      />

      <AlertDialog open={confirmNewComputer} onOpenChange={setConfirmNewComputer}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("sessions:computerUse.newTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("sessions:computerUse.newDescription")}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t("sessions:computerUse.cancel")}</AlertDialogCancel>
            <AlertDialogAction
              onClick={() => {
                handleNewComputerOperation();
              }}
            >
              {t("sessions:computerUse.newConfirm")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {/* Mobile Sessions Sidebar */}
      {isMobileSidebarOpen ? (
        <div
          ref={mobileSidebarDialogRef}
          className="fixed inset-0 z-50 flex lg:hidden"
          role="dialog"
          aria-modal="true"
          tabIndex={-1}
        >
          <button
            type="button"
            className="absolute inset-0 bg-black/40"
            aria-label={t("common:sidebar.close")}
            onClick={handleCloseMobileSidebar}
          />
          <div
            ref={mobileSidebarPanelRef}
            tabIndex={-1}
            className="relative flex h-full w-[min(86vw,360px)] flex-col border-r border-border bg-background pt-[var(--safe-top)] shadow-2xl"
          >
            <div className="min-h-0 flex-1">
              <SessionsSidebar
                onDeleteSession={handleDeleteSession}
                onSelectSession={handleSelectSession}
                onRenameSession={renameSession}
                onArchiveSession={archiveSession}
                onUnarchiveSession={unarchiveSession}
                onRecordSessionMemory={handleRecordSessionMemory}
                onBulkArchiveSessions={bulkArchiveSessions}
                onBulkUnarchiveSessions={bulkUnarchiveSessions}
                onBulkDeleteSessions={bulkDeleteSessions}
                onRefreshSessions={handleRefreshSessions}
                onRefreshArchivedSessions={refreshArchivedSessions}
                onLoadMoreSessions={loadMoreSessions}
                onLoadMoreArchivedSessions={loadMoreArchivedSessions}
                onOpenCreateDialog={handleOpenCreateDialog}
                onCreateSessionInDir={handleCreateSessionInDir}
                onOpenComputerUse={handleOpenComputerUse}
                computerSession={computerSessionSummary}
                onNewComputerOperation={requestNewComputerOperation}
                onOpenImBridge={handleOpenImBridge}
                onClose={handleCloseMobileSidebar}
                streamStatus={streamStatus}
                selectedSessionId={selectedSessionId}
                sessions={chatSessionSummaries}
                archivedSessions={archivedSessionSummaries}
                hasMoreSessions={hasMoreSessions}
                hasMoreArchivedSessions={hasMoreArchivedSessions}
                isLoadingMore={isLoadingMore}
                isLoadingMoreArchived={isLoadingMoreArchived}
                isLoadingArchived={isLoadingArchived}
                searchQuery={searchQuery}
                onSearchQueryChange={handleSearchQueryChange}
              />
            </div>
            <UserFooter
              username={currentUser.username}
              isAdmin={isAdmin}
              showSignOut={currentUser.auth_mode !== "local"}
              onLogout={handleLogout}
              className="flex flex-col gap-1 border-t px-3 py-2"
              userRowClassName="flex items-center gap-1 min-w-0"
              controlsRowClassName="flex flex-col items-center"
              togglesClassName="flex flex-col items-center gap-2"
            />
          </div>
        </div>
      ) : null}
    </PromptInputProvider>
  );
}

function AppWithBranding() {
  return (
    <BrandingProvider>
      <App />
    </BrandingProvider>
  );
}

export default AppWithBranding;
