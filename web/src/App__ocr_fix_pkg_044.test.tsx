/**
 * Regression tests for the OCR fix package pkg_044 (web/src/App.tsx).
 *
 * Each describe block covers one verified finding. The mocks mirror the ones in
 * App.test.tsx, but keep the session store observable so state updates made by
 * the App itself (selection, list mutations) re-render like the real hook does.
 */
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { useSyncExternalStore } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";
import App from "./App";

type AnySession = {
  sessionId: string;
  title: string;
  lastUpdated: Date;
  workDir: string;
  agentName?: string | null;
  status?: { state: string };
};

const makeSession = (
  sessionId: string,
  extra: Partial<AnySession> = {},
): AnySession => ({
  sessionId,
  title: sessionId,
  lastUpdated: new Date(0),
  workDir: "/work",
  ...extra,
});

const harness = vi.hoisted(() => {
  const listeners = new Set<() => void>();
  const store = {
    snapshot: 0,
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
    isLoading: false,
    isLoadingMore: false,
    isLoadingArchived: false,
    searchQuery: "",
    error: null as string | null,
    subscribe: (listener: () => void) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    emit: () => {
      store.snapshot += 1;
      for (const listener of listeners) listener();
    },
    selectSession: vi.fn((sessionId: string) => {
      store.selectedSessionId = sessionId;
      store.emit();
    }),
  };
  const actions = {
    createSession: vi.fn(),
    deleteSession: vi.fn(),
    bulkDeleteSessions: vi.fn(),
    refreshSession: vi.fn(),
    refreshSessions: vi.fn(),
    refreshArchivedSessions: vi.fn(),
  };
  return { store, actions };
});

const authState = vi.hoisted(() => ({
  currentUser: {
    user_id: "user-1",
    username: "user",
    auth_mode: "local",
  } as null | { user_id: string; username: string; auth_mode?: string },
  isLoading: false,
}));

const memoryMock = vi.hoisted(() => ({
  handler: null as null | ((event: {
    type: string;
    session_id: string;
    error?: string;
  }) => void),
  archiveSessionMemory: vi.fn(),
  refreshRecentSummaries: vi.fn(),
  recentItems: [] as Array<{ session_id: string; created_at: number }>,
}));

const sidebarCapture = vi.hoisted(() => ({
  props: null as null | Record<string, unknown>,
}));

const queueMock = vi.hoisted(() => ({
  forgetSessionQueue: vi.fn(),
}));

const resizableCapture = vi.hoisted(() => ({
  handle: {
    collapse: vi.fn(),
    expand: vi.fn(),
    isCollapsed: () => false,
  },
  onResize: null as null | ((size: { inPixels: number }) => void),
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
  PromptInputProvider: ({ children }: { children?: ReactNode }) => (
    <>{children}</>
  ),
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
  useAuth: () => ({
    currentUser: authState.currentUser,
    isLoading: authState.isLoading,
    isAdmin: false,
    login: vi.fn(),
    logout: vi.fn(),
  }),
}));
vi.mock("./hooks/useSessions", () => ({
  useSessions: () => {
    useSyncExternalStore(
      harness.store.subscribe,
      () => harness.store.snapshot,
    );
    const store = harness.store;
    return {
      sessions: store.sessions,
      archivedSessions: store.archivedSessions,
      selectedSessionId: store.selectedSessionId,
      isLoading: store.isLoading,
      createSession: harness.actions.createSession,
      deleteSession: harness.actions.deleteSession,
      selectSession: store.selectSession,
      uploadSessionFile: vi.fn(),
      getSessionFile: vi.fn(),
      getSessionFileUrl: vi.fn(),
      listSessionDirectory: vi.fn(),
      refreshSession: harness.actions.refreshSession,
      refreshSessions: harness.actions.refreshSessions,
      refreshArchivedSessions: harness.actions.refreshArchivedSessions,
      loadMoreSessions: vi.fn(),
      loadMoreArchivedSessions: vi.fn(),
      hasMoreSessions: store.hasMoreSessions,
      hasMoreArchivedSessions: store.hasMoreArchivedSessions,
      isLoadingMore: store.isLoadingMore,
      isLoadingMoreArchived: false,
      isLoadingArchived: store.isLoadingArchived,
      searchQuery: store.searchQuery,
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
      bulkDeleteSessions: harness.actions.bulkDeleteSessions,
      forkSession: vi.fn(),
      error: store.error,
    };
  },
}));
vi.mock("./hooks/useMemory", () => ({
  archiveSessionMemory: memoryMock.archiveSessionMemory,
  useMemoryEvents: (handler: typeof memoryMock.handler) => {
    memoryMock.handler = handler;
  },
  useRecentSummaries: () => ({
    items: memoryMock.recentItems,
    refresh: memoryMock.refreshRecentSummaries,
  }),
}));
vi.mock("./hooks/useSessionAttention", () => ({
  useSessionAttention: () => [],
}));
vi.mock("./features/chat/queue-store", () => ({
  useQueueStore: Object.assign(() => undefined, {
    getState: () => ({ forgetSessionQueue: queueMock.forgetSessionQueue }),
  }),
}));
vi.mock("./features/chat/chat-workspace-container", () => ({
  ChatWorkspaceContainer: () => null,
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
vi.mock("./components/ui/resizable", () => ({
  ResizablePanel: ({
    children,
    className,
    elementRef,
    panelRef,
    onResize,
  }: {
    children?: ReactNode;
    className?: string;
    elementRef?: { current: HTMLDivElement | null };
    panelRef?: { current: unknown };
    onResize?: (size: { inPixels: number }) => void;
  }) => {
    if (panelRef && panelRef.current === null) {
      panelRef.current = resizableCapture.handle;
    }
    resizableCapture.onResize = onResize ?? resizableCapture.onResize;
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
  consumeAuthTokenFromUrl: () => null,
  setAuthToken: vi.fn(),
}));

const desktopMatchMedia = () =>
  vi.fn().mockImplementation((query: string) => ({
    matches: true,
    media: query,
    onchange: null,
    addListener: () => undefined,
    removeListener: () => undefined,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
    dispatchEvent: () => false,
  }));

const directoryNotFound = (path: string) =>
  Object.assign(new Error(`Directory does not exist: ${path}`), {
    isDirectoryNotFound: true,
  });

const flush = async () => {
  await act(async () => {
    await Promise.resolve();
    await new Promise((resolve) => {
      window.setTimeout(resolve, 5);
    });
  });
};

const sidebarProps = () =>
  sidebarCapture.props as Record<string, unknown> & {
    onBulkDeleteSessions: (ids: string[]) => Promise<number>;
    onCreateSessionInDir: (workDir: string) => Promise<void>;
    onRecordSessionMemory: (sessionId: string) => Promise<void>;
    onNewComputerOperation: () => Promise<void>;
    sessions: Array<{ id: string; archiveState: string }>;
    computerSession: { id: string } | null;
  };

beforeEach(() => {
  window.history.replaceState({}, "", "/");
  window.sessionStorage.clear();
  window.localStorage.clear();
  window.matchMedia = desktopMatchMedia();
  authState.currentUser = {
    user_id: "user-1",
    username: "user",
    auth_mode: "local",
  };
  authState.isLoading = false;
  harness.store.snapshot = 0;
  harness.store.selectedSessionId = "";
  harness.store.sessions = [];
  harness.store.archivedSessions = [];
  harness.store.hasMoreSessions = false;
  harness.store.hasMoreArchivedSessions = false;
  harness.store.isLoading = false;
  harness.store.isLoadingMore = false;
  harness.store.isLoadingArchived = false;
  harness.store.searchQuery = "";
  harness.store.error = null;
  harness.actions.createSession.mockReset();
  harness.actions.deleteSession.mockReset().mockResolvedValue(true);
  harness.actions.bulkDeleteSessions.mockReset();
  harness.actions.refreshSession.mockReset().mockResolvedValue(null);
  harness.actions.refreshSessions.mockReset();
  harness.actions.refreshArchivedSessions.mockReset();
  memoryMock.handler = null;
  memoryMock.recentItems = [];
  memoryMock.archiveSessionMemory.mockReset().mockResolvedValue(undefined);
  memoryMock.refreshRecentSummaries.mockReset();
  sidebarCapture.props = null;
  queueMock.forgetSessionQueue.mockReset();
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  window.history.replaceState({}, "", "/");
});

describe("C0272 bulk delete clears the queues of the deleted sessions", () => {
  it("forgets every requested queue when the bulk delete succeeds", async () => {
    harness.store.sessions = [makeSession("a"), makeSession("b")];
    harness.actions.bulkDeleteSessions.mockResolvedValue(2);
    render(<App />);

    await act(async () => {
      await sidebarProps().onBulkDeleteSessions(["a", "b"]);
    });

    expect(queueMock.forgetSessionQueue).toHaveBeenCalledWith("a");
    expect(queueMock.forgetSessionQueue).toHaveBeenCalledWith("b");
  });

  it("keeps the queue of a session whose delete failed in a partial failure", async () => {
    harness.store.sessions = [makeSession("a"), makeSession("b")];
    harness.actions.bulkDeleteSessions.mockImplementation(async () => {
      // Mirrors useSessions: successful ids leave the list before the throw.
      harness.store.sessions = harness.store.sessions.filter(
        (s) => s.sessionId !== "a",
      );
      harness.store.emit();
      throw new Error("Failed to delete 1 of 2 sessions");
    });
    render(<App />);

    await act(async () => {
      await expect(
        sidebarProps().onBulkDeleteSessions(["a", "b"]),
      ).rejects.toThrow("Failed to delete 1 of 2 sessions");
      await new Promise((resolve) => {
        window.setTimeout(resolve, 5);
      });
    });

    expect(queueMock.forgetSessionQueue).toHaveBeenCalledWith("a");
    expect(queueMock.forgetSessionQueue).not.toHaveBeenCalledWith("b");
  });
});

describe("C0273 hidden sidebar layers leave the tab order", () => {
  const layers = () => {
    const collapsed = screen.getByLabelText("common:sidebar.expand")
      .parentElement as HTMLElement;
    const expanded = collapsed.nextElementSibling as HTMLElement;
    return { collapsed, expanded };
  };

  it("marks the inactive layer inert and hidden, and swaps on collapse", () => {
    render(<App />);

    let { collapsed, expanded } = layers();
    // Expanded state: the collapsed strip is the hidden one.
    expect(collapsed.hasAttribute("inert")).toBe(true);
    expect(collapsed.getAttribute("aria-hidden")).toBe("true");
    expect(expanded.hasAttribute("inert")).toBe(false);
    expect(expanded.getAttribute("aria-hidden")).not.toBe("true");

    act(() => {
      resizableCapture.onResize?.({ inPixels: 48 });
    });

    ({ collapsed, expanded } = layers());
    expect(collapsed.hasAttribute("inert")).toBe(false);
    expect(collapsed.getAttribute("aria-hidden")).not.toBe("true");
    expect(expanded.hasAttribute("inert")).toBe(true);
    expect(expanded.getAttribute("aria-hidden")).toBe("true");
  });
});

describe("C1487 create-in-dir deep link reports a missing directory", () => {
  it("toasts the missing directory and keeps the URL params for a retry", async () => {
    window.history.replaceState(
      {},
      "",
      "/?action=create-in-dir&workDir=%2Fmissing",
    );
    harness.actions.createSession.mockRejectedValue(directoryNotFound("/missing"));

    render(<App />);
    await flush();

    expect(harness.actions.createSession).toHaveBeenCalledWith("/missing");
    expect(toast.error).toHaveBeenCalledWith(
      "sessions:createDir.title",
      expect.objectContaining({
        description: directoryNotFound("/missing").message,
      }),
    );
    const params = new URLSearchParams(window.location.search);
    expect(params.get("action")).toBe("create-in-dir");
    expect(params.get("workDir")).toBe("/missing");
  });

  it("strips the URL params once the session was created", async () => {
    window.history.replaceState(
      {},
      "",
      "/?action=create-in-dir&workDir=%2Fwork",
    );
    harness.actions.createSession.mockResolvedValue(
      makeSession("new-1"),
    );

    render(<App />);
    await flush();

    const params = new URLSearchParams(window.location.search);
    expect(params.get("action")).toBeNull();
    expect(params.get("workDir")).toBeNull();
  });
});

describe("C1488 directory '+' button failure is handled", () => {
  it("resolves without an unhandled rejection and toasts a missing directory", async () => {
    harness.actions.createSession.mockRejectedValue(directoryNotFound("/gone"));
    render(<App />);

    await act(async () => {
      await sidebarProps().onCreateSessionInDir("/gone");
    });

    expect(toast.error).toHaveBeenCalledWith(
      "sessions:createDir.title",
      expect.objectContaining({ description: directoryNotFound("/gone").message }),
    );
  });
});

describe("C1489 an empty loaded active list still validates ?session=", () => {
  it("keeps the deep link while loading and clears a bogus id once loaded empty", async () => {
    window.history.replaceState({}, "", "/?session=ghost-1");
    harness.store.isLoading = true;

    render(<App />);
    await flush();

    expect(harness.store.selectedSessionId).toBe("ghost-1");
    expect(new URLSearchParams(window.location.search).get("session")).toBe(
      "ghost-1",
    );

    // Loaded and genuinely empty (all archived / new account): still validated.
    await act(async () => {
      harness.store.isLoading = false;
      harness.store.emit();
    });
    await flush();

    expect(harness.store.selectedSessionId).toBe("");
    expect(new URLSearchParams(window.location.search).get("session")).toBeNull();
  });
});

describe("C1490 externally opened exemption is user-scoped and verified", () => {
  it("does not exempt a session marked by another user", async () => {
    window.sessionStorage.setItem(
      "kimo_external_sessions:user-2",
      JSON.stringify(["ext-1"]),
    );
    window.history.replaceState({}, "", "/?session=ext-1");

    render(<App />);
    await flush();

    expect(harness.actions.refreshSession).not.toHaveBeenCalled();
    expect(harness.store.selectedSessionId).toBe("");
    expect(new URLSearchParams(window.location.search).get("session")).toBeNull();
  });

  it("drops the exemption and the selection when the session is gone", async () => {
    window.sessionStorage.setItem(
      "kimo_external_sessions:user-1",
      JSON.stringify(["ext-1"]),
    );
    window.history.replaceState({}, "", "/?session=ext-1");
    harness.actions.refreshSession.mockResolvedValue(null);

    render(<App />);
    await flush();

    expect(harness.actions.refreshSession).toHaveBeenCalledWith("ext-1");
    expect(harness.store.selectedSessionId).toBe("");
    expect(new URLSearchParams(window.location.search).get("session")).toBeNull();
    expect(
      window.sessionStorage.getItem("kimo_external_sessions:user-1") ?? "[]",
    ).not.toContain("ext-1");
  });
});

describe("C1492 stale archive errors are cleared", () => {
  const archiveState = () =>
    sidebarProps().sessions.find((s) => s.id === "s-1")?.archiveState;

  it("clears the red dot when another tab's archive completes", async () => {
    harness.store.sessions = [makeSession("s-1")];
    memoryMock.archiveSessionMemory.mockRejectedValue(
      new Error("archive already running"),
    );
    render(<App />);

    await act(async () => {
      await sidebarProps().onRecordSessionMemory("s-1");
    });
    expect(archiveState()).toBe("red");

    await act(async () => {
      memoryMock.handler?.({
        type: "archive.completed",
        session_id: "s-1",
      });
    });

    expect(archiveState()).not.toBe("red");
  });

  it("clears the red dot when a polled summary is newer than the failure", async () => {
    harness.store.sessions = [makeSession("s-1")];
    memoryMock.archiveSessionMemory.mockRejectedValue(new Error("boom"));
    const { rerender } = render(<App />);

    await act(async () => {
      await sidebarProps().onRecordSessionMemory("s-1");
    });
    expect(archiveState()).toBe("red");

    memoryMock.recentItems = [
      {
        session_id: "s-1",
        created_at: Math.floor(Date.now() / 1000) + 5,
      },
    ];
    rerender(<App />);

    expect(archiveState()).not.toBe("red");
  });
});

describe("C2153 create-in-dir waits for authentication", () => {
  it("does not create or strip the URL before login, and runs after it", async () => {
    window.history.replaceState(
      {},
      "",
      "/?action=create-in-dir&workDir=%2Fwork",
    );
    authState.currentUser = null;
    harness.actions.createSession.mockResolvedValue(makeSession("new-1"));

    const { rerender } = render(<App />);
    await flush();

    expect(harness.actions.createSession).not.toHaveBeenCalled();
    expect(
      new URLSearchParams(window.location.search).get("action"),
    ).toBe("create-in-dir");

    authState.currentUser = {
      user_id: "user-1",
      username: "user",
      auth_mode: "password",
    };
    rerender(<App />);
    await flush();

    expect(harness.actions.createSession).toHaveBeenCalledWith("/work");
    expect(
      new URLSearchParams(window.location.search).get("action"),
    ).toBeNull();
  });
});

describe("C2154 session state is isolated per signed-in user", () => {
  it("does not toast the unauthenticated list error on the login page", () => {
    authState.currentUser = null;
    harness.store.error = "Request failed with 401";

    render(<App />);

    expect(toast.error).not.toHaveBeenCalled();
  });

  it("clears the previous user's selection and refetches the lists on user change", async () => {
    harness.store.error = "Request failed with 401";
    harness.store.selectedSessionId = "s-1";
    harness.store.sessions = [makeSession("s-1")];
    render(<App />);

    expect(toast.error).toHaveBeenCalled();
    expect(harness.actions.refreshSessions).not.toHaveBeenCalled();

    authState.currentUser = {
      user_id: "user-2",
      username: "other",
      auth_mode: "password",
    };
    await act(async () => {
      harness.store.emit();
    });
    // Re-render via the store subscription; the auth change is read on render.
    harness.store.emit();
    await flush();

    expect(harness.store.selectedSessionId).toBe("");
    expect(harness.actions.refreshSessions).toHaveBeenCalled();
    expect(harness.actions.refreshArchivedSessions).toHaveBeenCalled();
  });
});

describe("C2156 the old computer-use session stays reachable", () => {
  const computerSession = () =>
    makeSession("cua-1", { agentName: "computer", status: { state: "idle" } });

  // The sidebar's entry only opens the confirmation dialog; the handler under
  // test runs from its confirm action.
  const confirmNewRun = async () => {
    await act(async () => {
      await sidebarProps().onNewComputerOperation();
    });
    const confirm = screen.getByText("sessions:computerUse.newConfirm");
    await act(async () => {
      fireEvent.click(confirm);
    });
    await flush();
  };

  it("keeps the surviving session in the sidebar list when its delete fails", async () => {
    harness.store.sessions = [computerSession()];
    harness.store.selectedSessionId = "cua-1";
    harness.actions.createSession.mockImplementation(async () => {
      const created = makeSession("cua-2", { agentName: "computer" });
      harness.store.sessions = [created, ...harness.store.sessions];
      harness.store.selectedSessionId = "cua-2";
      harness.store.emit();
      return created;
    });
    harness.actions.deleteSession.mockResolvedValue(false);
    render(<App />);

    await confirmNewRun();

    expect(harness.actions.deleteSession).toHaveBeenCalledWith("cua-1");
    const props = sidebarProps();
    expect(props.computerSession?.id).toBe("cua-2");
    // The old session is no longer filtered into invisibility.
    expect(props.sessions.map((s) => s.id)).toContain("cua-1");
  });

  it("does not try to delete the old session once it became busy", async () => {
    harness.store.sessions = [computerSession()];
    harness.actions.createSession.mockImplementation(async () => {
      const created = makeSession("cua-2", { agentName: "computer" });
      harness.store.sessions = [
        created,
        makeSession("cua-1", {
          agentName: "computer",
          status: { state: "busy" },
        }),
      ];
      harness.store.emit();
      return created;
    });
    render(<App />);

    await confirmNewRun();

    expect(harness.actions.deleteSession).not.toHaveBeenCalled();
    expect(toast.info).toHaveBeenCalled();
  });

  it("does not override a selection the user made while the delete was in flight", async () => {
    harness.store.sessions = [computerSession(), makeSession("other")];
    harness.store.selectedSessionId = "cua-1";
    harness.actions.createSession.mockImplementation(async () => {
      const created = makeSession("cua-2", { agentName: "computer" });
      harness.store.sessions = [created, ...harness.store.sessions];
      harness.store.selectedSessionId = "cua-2";
      harness.store.emit();
      return created;
    });
    harness.actions.deleteSession.mockImplementation(async () => {
      harness.store.selectedSessionId = "other";
      harness.store.emit();
      return true;
    });
    render(<App />);

    await confirmNewRun();

    expect(harness.store.selectedSessionId).toBe("other");
  });
});
