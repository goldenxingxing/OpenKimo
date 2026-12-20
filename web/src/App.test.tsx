import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";
import App from "./App";

type MockSession = {
  sessionId: string;
  title: string;
  lastUpdated: Date;
  workDir: string;
};

const makeSession = (sessionId: string): MockSession => ({
  sessionId,
  title: sessionId,
  lastUpdated: new Date(0),
  workDir: "/work",
});

const sessionsState = vi.hoisted(() => ({
  selectedSessionId: "",
  sessions: [] as Array<{
    sessionId: string;
    title: string;
    lastUpdated: Date;
    workDir: string;
    agentName?: string | null;
    status?: { state: string };
  }>,
  archivedSessions: [] as Array<{
    sessionId: string;
    title: string;
    lastUpdated: Date;
    workDir: string;
    agentName?: string | null;
  }>,
  hasMoreSessions: false,
  hasMoreArchivedSessions: false,
  isLoadingArchived: false,
}));

const sessionActions = vi.hoisted(() => ({
  createSession: vi.fn(),
  // The real hook resolves a boolean; `undefined` would silently mean "failed".
  deleteSession: vi.fn().mockResolvedValue(true),
}));

const authBootstrap = vi.hoisted(() => ({  urlToken: null as string | null,
  calls: [] as string[],
}));

const memoryMock = vi.hoisted(() => ({
  handler: null as null | ((event: {
    type: string;
    session_id: string;
    error?: string;
  }) => void),
  refreshRecentSummaries: vi.fn(),
}));

const sidebarCapture = vi.hoisted(() => ({
  props: null as null | Record<string, unknown>,
}));

vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  const i18n = {
    resolvedLanguage: "en",
    language: "en",
    changeLanguage: vi.fn(),
  };
  return {
    useTranslation: () => ({ t, i18n }),
    initReactI18next: { type: "3rdParty", init: () => undefined },
  };
});
vi.mock("./i18n", () => ({
  default: { t: (key: string) => key },
  normalizeLanguage: (language: string | undefined) => language ?? "en",
}));
vi.mock("sonner", () => ({
  toast: Object.assign(vi.fn(), {
    error: vi.fn(),
    success: vi.fn(),
    info: vi.fn(),
  }),
}));
vi.mock("@ai-elements", () => ({
  PromptInputProvider: ({ children }: { children?: ReactNode }) => <>{children}</>,
}));
vi.mock("./hooks/use-theme", () => ({
  useTheme: () => ({
    theme: "light",
    setTheme: vi.fn(),
    toggleThemeWithTransition: vi.fn(),
  }),
}));
vi.mock("./hooks/useBranding", () => ({
  BrandingProvider: ({ children }: { children?: ReactNode }) => <>{children}</>,
  useBranding: () => ({ config: null }),
}));
vi.mock("./hooks/useAuth", () => ({
  useAuth: () => {
    authBootstrap.calls.push("useAuth");
    return {
      currentUser: { username: "user", auth_mode: "local" },
      isLoading: false,
      isAdmin: false,
      login: vi.fn(),
      logout: vi.fn(),
    };
  },
}));
vi.mock("./hooks/useSessions", () => ({
  useSessions: () => ({
    sessions: sessionsState.sessions,
    archivedSessions: sessionsState.archivedSessions,
    selectedSessionId: sessionsState.selectedSessionId,
    createSession: sessionActions.createSession,
    deleteSession: sessionActions.deleteSession,
    selectSession: (id: string) => {
      sessionsState.selectedSessionId = id;
    },
    uploadSessionFile: vi.fn(),
    getSessionFile: vi.fn(),
    getSessionFileUrl: vi.fn(),
    listSessionDirectory: vi.fn(),
    refreshSession: vi.fn(),
    refreshSessions: vi.fn(),
    refreshArchivedSessions: vi.fn(),
    loadMoreSessions: vi.fn(),
    loadMoreArchivedSessions: vi.fn(),
    hasMoreSessions: sessionsState.hasMoreSessions,
    hasMoreArchivedSessions: sessionsState.hasMoreArchivedSessions,
    isLoadingMore: false,
    isLoadingMoreArchived: false,
    isLoadingArchived: sessionsState.isLoadingArchived,
    searchQuery: "",
    setSearchQuery: vi.fn(),
    applySessionStatus: vi.fn(),
    fetchWorkDirs: vi.fn(),
    fetchStartupDir: vi.fn(),
    renameSession: vi.fn(),
    generateTitle: vi.fn(),
    updateSessionModel: vi.fn(),
    archiveSession: vi.fn(),
    unarchiveSession: vi.fn(),
    bulkArchiveSessions: vi.fn(),
    bulkUnarchiveSessions: vi.fn(),
    bulkDeleteSessions: vi.fn(),
    forkSession: vi.fn(),
    error: null,
  }),
}));
vi.mock("./hooks/useMemory", () => ({
  archiveSessionMemory: vi.fn().mockResolvedValue(undefined),
  useMemoryEvents: (handler: typeof memoryMock.handler) => {
    memoryMock.handler = handler;
  },
  useRecentSummaries: () => ({
    items: [],
    refresh: memoryMock.refreshRecentSummaries,
  }),
}));
vi.mock("./hooks/useSessionAttention", () => ({
  useSessionAttention: () => [],
}));
vi.mock("./features/chat/queue-store", () => ({
  useQueueStore: Object.assign(() => undefined, {
    getState: () => ({ forgetSessionQueue: vi.fn() }),
  }),
}));
vi.mock("./features/chat/chat-workspace-container", () => ({
  ChatWorkspaceContainer: ({
    onOpenSidebar,
  }: {
    onOpenSidebar?: () => void;
  }) => (
    <button type="button" data-testid="open-sidebar" onClick={onOpenSidebar} />
  ),
}));
vi.mock("./features/sessions/sessions", () => ({
  SessionsSidebar: (props: Record<string, unknown>) => {
    sidebarCapture.props = props;
    return null;
  },
}));
vi.mock("./features/sessions/create-session-dialog", () => ({
  CreateSessionDialog: () => null,
}));
vi.mock("./features/im-bridge/im-bridge-page", () => ({
  ImBridgePage: () => null,
}));
vi.mock("./features/auth/login-page", () => ({ LoginPage: () => null }));
vi.mock("./features/admin/admin-page", () => ({ AdminPage: () => null }));
vi.mock("./components/ui/sonner", () => ({ Toaster: () => null }));
vi.mock("./components/user-footer", () => ({
  UserFooter: () => <div data-testid="user-footer" />,
}));
const resizableCapture = vi.hoisted(() => ({
  handle: {
    collapse: vi.fn(),
    expand: vi.fn(),
    isCollapsed: () => false,
  },
}));

vi.mock("./components/ui/resizable", () => ({
  ResizablePanel: ({
    children,
    className,
    elementRef,
    panelRef,
  }: {
    children?: ReactNode;
    className?: string;
    elementRef?: { current: HTMLDivElement | null };
    panelRef?: { current: unknown };
  }) => {
    // Wire the imperative handle the app collapses/expands through.
    if (panelRef && panelRef.current === null) {
      panelRef.current = resizableCapture.handle;
    }
    return (
      <div ref={elementRef as never} className={className}>
        {children}
      </div>
    );
  },
  ResizablePanelGroup: ({ children }: { children?: ReactNode }) => (
    <div>{children}</div>
  ),
}));
vi.mock("./lib/auth", () => ({
  consumeAuthTokenFromUrl: () => {
    authBootstrap.calls.push("consumeAuthTokenFromUrl");
    return authBootstrap.urlToken;
  },
  setAuthToken: (token: string) => {
    authBootstrap.calls.push(`setAuthToken:${token}`);
  },
}));

beforeEach(() => {
  authBootstrap.urlToken = null;
  authBootstrap.calls = [];
  memoryMock.handler = null;
  sidebarCapture.props = null;
  sessionsState.selectedSessionId = "";
  sessionsState.sessions = [];
  sessionsState.archivedSessions = [];
  sessionsState.hasMoreSessions = false;
  sessionsState.hasMoreArchivedSessions = false;
  sessionsState.isLoadingArchived = false;
  window.sessionStorage.clear();
  window.localStorage.clear();
  window.matchMedia = vi.fn().mockImplementation((query: string) => ({
    matches: true,
    media: query,
    onchange: null,
    addListener: () => undefined,
    removeListener: () => undefined,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
    dispatchEvent: () => false,
  }));
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  window.history.replaceState({}, "", "/");
});

describe("App URL session sync", () => {
  it("does not strip ?session= on mount while the restored selection is still propagating", () => {
    window.history.replaceState({}, "", "/?session=abc-123");

    render(<App />);

    // The URL-restore effect runs first in the mount commit and only queues
    // the selection; the URL-sync effect must not treat its own first run as
    // "selection cleared" and strip the deep link.
    expect(new URLSearchParams(window.location.search).get("session")).toBe(
      "abc-123",
    );
  });

  it("syncs the URL once the selection changes after the first run", () => {
    window.history.replaceState({}, "", "/");
    const { rerender } = render(<App />);
    expect(new URLSearchParams(window.location.search).get("session")).toBeNull();

    sessionsState.selectedSessionId = "abc-123";
    rerender(<App />);

    expect(new URLSearchParams(window.location.search).get("session")).toBe(
      "abc-123",
    );
  });
});

describe("App archived selection guard", () => {
  it("keeps ?session= for an archived session while the archived list is still loading", () => {
    window.history.replaceState({}, "", "/?session=arch-1");
    // The active list resolved first; the archived list is still in flight,
    // so "arch-1" is not in archivedSessions yet.
    sessionsState.sessions = [makeSession("active-1")];
    sessionsState.isLoadingArchived = true;

    const { rerender } = render(<App />);
    // Propagate the URL-restored selection into the validation effect.
    rerender(<App />);

    expect(sessionsState.selectedSessionId).toBe("arch-1");
    expect(new URLSearchParams(window.location.search).get("session")).toBe(
      "arch-1",
    );
  });

  it("keeps ?session= when the archived session may sit on an unloaded page", () => {
    window.history.replaceState({}, "", "/?session=arch-1");
    sessionsState.sessions = [makeSession("active-1")];
    // First archived page loaded, but more pages exist — "arch-1" may be on
    // one of them.
    sessionsState.archivedSessions = [makeSession("arch-0")];
    sessionsState.hasMoreArchivedSessions = true;

    const { rerender } = render(<App />);
    rerender(<App />);

    expect(sessionsState.selectedSessionId).toBe("arch-1");
    expect(new URLSearchParams(window.location.search).get("session")).toBe(
      "arch-1",
    );
  });

  it("still clears ?session= once every list is fully loaded and the id is missing", () => {
    window.history.replaceState({}, "", "/?session=ghost-1");
    sessionsState.sessions = [makeSession("active-1")];
    sessionsState.archivedSessions = [makeSession("arch-0")];

    const { rerender } = render(<App />);
    // Propagate the restored selection: the guard clears it.
    rerender(<App />);
    expect(sessionsState.selectedSessionId).toBe("");
    // Propagate the cleared selection (the real hook would re-render here):
    // the URL sync now strips the param for good.
    rerender(<App />);

    expect(
      new URLSearchParams(window.location.search).get("session"),
    ).toBeNull();
  });
});

describe("App sidebar user footer", () => {
  it("renders the shared UserFooter instead of an inline copy on desktop", () => {
    window.history.replaceState({}, "", "/");
    render(<App />);

    expect(screen.getAllByTestId("user-footer")).toHaveLength(1);
    // No inline copy of the username/admin/logout row survives next to it.
    expect(screen.queryByTitle("common:user.signOut")).toBeNull();
    expect(screen.queryByTitle("common:user.adminPanel")).toBeNull();
  });

  it("renders the shared UserFooter in the mobile drawer instead of an inline copy", () => {
    window.history.replaceState({}, "", "/");
    // Simulate a mobile viewport so the drawer (not the desktop panel) is
    // the sidebar surface.
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: () => undefined,
      removeListener: () => undefined,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
      dispatchEvent: () => false,
    }));
    render(<App />);

    fireEvent.click(screen.getByTestId("open-sidebar"));

    expect(screen.getAllByTestId("user-footer")).toHaveLength(1);
    // No inline copy of the username/admin/logout row survives next to it.
    expect(screen.queryByTitle("common:user.signOut")).toBeNull();
    expect(screen.queryByTitle("common:user.adminPanel")).toBeNull();
  });
});

describe("App URL token bootstrap", () => {
  it("consumes the ?token= credential into localStorage before useAuth runs", () => {
    window.history.replaceState({}, "", "/?token=deep-link-token");
    authBootstrap.urlToken = "deep-link-token";

    render(<App />);

    // The token must be stored before useAuth is even called: its initial
    // getMe() fires from a mount effect, and no effect ordering or
    // getAuthHeader URL fallback may be needed for the token to be visible.
    const consumeIndex = authBootstrap.calls.indexOf("consumeAuthTokenFromUrl");
    const setIndex = authBootstrap.calls.indexOf(
      "setAuthToken:deep-link-token",
    );
    const useAuthIndex = authBootstrap.calls.indexOf("useAuth");
    expect(consumeIndex).toBeGreaterThanOrEqual(0);
    expect(setIndex).toBeGreaterThan(consumeIndex);
    expect(useAuthIndex).toBeGreaterThan(setIndex);
  });

  it("stores nothing when the URL carries no token", () => {
    window.history.replaceState({}, "", "/");

    render(<App />);

    expect(
      authBootstrap.calls.some((call) => call.startsWith("setAuthToken")),
    ).toBe(false);
  });
});

describe("App sidebar animation timer", () => {
  function sidebarPanel(): HTMLElement {
    // expand button -> collapsed strip div -> ResizablePanel div (elementRef).
    const button = screen.getByLabelText("common:sidebar.expand");
    const panel = button.parentElement?.parentElement;
    if (!panel) throw new Error("sidebar panel not found");
    return panel as HTMLElement;
  }

  it("restarts the 250ms timer on a second toggle instead of ending the new animation early", () => {
    vi.useFakeTimers();
    try {
      window.history.replaceState({}, "", "/");
      render(<App />);
      const panel = sidebarPanel();
      const expandButton = screen.getByLabelText("common:sidebar.expand");

      fireEvent.click(expandButton);
      expect(panel.style.transition).toContain("250ms");

      // 200 ms into the first animation, toggle again: the old effect-based
      // timer would fire 50 ms later and strip the transition mid-animation.
      act(() => {
        vi.advanceTimersByTime(200);
      });
      fireEvent.click(expandButton);

      act(() => {
        vi.advanceTimersByTime(200);
      });
      expect(panel.style.transition).toContain("250ms");

      // 250 ms after the second click the restarted timer ends the animation.
      act(() => {
        vi.advanceTimersByTime(100);
      });
      expect(panel.style.transition).toBe("");
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("App mobile sidebar dialog accessibility", () => {
  function renderMobileDrawer() {
    window.history.replaceState({}, "", "/");
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: () => undefined,
      removeListener: () => undefined,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
      dispatchEvent: () => false,
    }));
    render(<App />);
    fireEvent.click(screen.getByTestId("open-sidebar"));
  }

  it("moves initial focus into the drawer and closes on Escape", () => {
    renderMobileDrawer();
    const dialog = screen.getByRole("dialog");

    expect(document.activeElement).not.toBe(document.body);
    expect(dialog.contains(document.activeElement)).toBe(true);

    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("keeps Tab/Shift+Tab focus inside the drawer", () => {
    renderMobileDrawer();
    const dialog = screen.getByRole("dialog");
    const backdrop = screen.getByLabelText("common:sidebar.close");

    // With a single focusable control, Tab wraps back onto it instead of
    // leaving the modal.
    backdrop.focus();
    fireEvent.keyDown(document, { key: "Tab" });
    expect(dialog.contains(document.activeElement)).toBe(true);

    backdrop.focus();
    fireEvent.keyDown(document, { key: "Tab", shiftKey: true });
    expect(dialog.contains(document.activeElement)).toBe(true);
  });
});

describe("App memory archive SSE gating", () => {
  const emitMemoryEvent = (event: {
    type: string;
    session_id: string;
    error?: string;
  }) => {
    act(() => {
      memoryMock.handler?.(event);
    });
  };

  it("ignores archive events for sessions this client never started", () => {
    window.history.replaceState({}, "", "/");
    render(<App />);

    // Another tab sharing the SSE bus completed/failed an archive: no toast,
    // no local error state — but a completion still refetches the summaries
    // so the sidebar dot can pick it up.
    emitMemoryEvent({ type: "archive.completed", session_id: "other-tab" });
    expect(toast.success).not.toHaveBeenCalled();
    expect(memoryMock.refreshRecentSummaries).toHaveBeenCalledTimes(1);

    emitMemoryEvent({
      type: "archive.failed",
      session_id: "other-tab",
      error: "boom",
    });
    expect(toast.error).not.toHaveBeenCalled();
  });

  it("toasts success when an archive this client started completes", async () => {
    window.history.replaceState({}, "", "/");
    render(<App />);

    const onRecordSessionMemory = sidebarCapture.props
      ?.onRecordSessionMemory as (id: string) => Promise<void>;
    await act(async () => {
      await onRecordSessionMemory("s-1");
    });

    emitMemoryEvent({ type: "archive.completed", session_id: "s-1" });

    expect(toast.success).toHaveBeenCalledWith("toasts:memory.savedTitle");
  });

  it("toasts the failure when an archive this client started fails", async () => {
    window.history.replaceState({}, "", "/");
    render(<App />);

    const onRecordSessionMemory = sidebarCapture.props
      ?.onRecordSessionMemory as (id: string) => Promise<void>;
    await act(async () => {
      await onRecordSessionMemory("s-1");
    });

    emitMemoryEvent({
      type: "archive.failed",
      session_id: "s-1",
      error: "archive-worker-boom",
    });

    expect(toast.error).toHaveBeenCalledWith("archive-worker-boom");
  });

  it("ignores a late duplicate event after the first one resolved the session", async () => {
    window.history.replaceState({}, "", "/");
    render(<App />);

    const onRecordSessionMemory = sidebarCapture.props
      ?.onRecordSessionMemory as (id: string) => Promise<void>;
    await act(async () => {
      await onRecordSessionMemory("s-1");
    });

    emitMemoryEvent({ type: "archive.completed", session_id: "s-1" });
    expect(toast.success).toHaveBeenCalledTimes(1);

    // A late failure event for the already-resolved session must not
    // overwrite the outcome or raise a second toast.
    emitMemoryEvent({
      type: "archive.failed",
      session_id: "s-1",
      error: "late",
    });
    expect(toast.error).not.toHaveBeenCalled();
    expect(toast.success).toHaveBeenCalledTimes(1);
  });
});

describe("App computer-use entry", () => {
  it("refuses a new run while the computer-use session is busy", async () => {
    window.history.replaceState({}, "", "/");
    sessionsState.sessions = [
      {
        sessionId: "cua-1",
        title: "computer",
        lastUpdated: new Date(0),
        workDir: "/work",
        agentName: "computer",
        status: { state: "busy" },
      },
    ];
    render(<App />);

    const onNewComputerOperation = sidebarCapture.props?.onNewComputerOperation as
      | (() => Promise<void>)
      | undefined;
    expect(onNewComputerOperation).toBeTypeOf("function");

    await act(async () => {
      await onNewComputerOperation?.();
    });

    // The server rejects deleting a busy session, so "create first, delete
    // after" left the old session alive where the list cannot reach it.
    expect(sessionActions.createSession).not.toHaveBeenCalled();
    expect(toast.info).toHaveBeenCalled();
  });
});
