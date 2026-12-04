import { act, renderHook, waitFor } from "@testing-library/react";
import { StrictMode, useEffect, type PropsWithChildren } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { SessionFromJSON } from "../lib/api/models/Session";
import {
  buildSessionApiUrl,
  buildSessionFileUrl,
  fetchSessionPages,
  isDirectoryResponse,
  mapArchivedSessionList,
  mergeRuntimeStatus,
  mergeUniqueSessions,
  normalizeSessionPath,
  readMutationErrorDetail,
  useSessions,
  type SessionWithBackground,
} from "./useSessions";

const mocks = vi.hoisted(() => ({
  listRaw: vi.fn(),
  getRaw: vi.fn(),
  deleteSession: vi.fn(),
  fileRaw: vi.fn(),
}));

vi.mock("../lib/apiClient", () => ({
  apiClient: {
    sessions: {
      listSessionsApiSessionsGetRaw: mocks.listRaw,
      getSessionApiSessionsSessionIdGetRaw: mocks.getRaw,
      deleteSessionApiSessionsSessionIdDelete: mocks.deleteSession,
      getSessionFileApiSessionsSessionIdFilesPathGetRaw: mocks.fileRaw,
    },
  },
}));

vi.mock("sonner", () => ({ toast: { error: vi.fn() } }));

const makeSession = (sessionId: string): SessionWithBackground => ({
  sessionId,
  title: sessionId,
  lastUpdated: new Date("2026-01-01T00:00:00Z"),
  status: {
    sessionId,
    state: "busy",
    seq: 1,
    updatedAt: new Date("2026-01-01T00:00:00Z"),
  },
});

const makeWireSession = (sessionId: string, archived = false) => ({
  session_id: sessionId,
  title: sessionId,
  last_updated: "2026-01-01T00:00:00Z",
  is_running: false,
  status: null,
  work_dir: "/work",
  session_dir: `/sessions/${sessionId}`,
  archived,
});

const apiRaw = (payload: unknown) => {
  const raw = new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
  return {
    raw,
    value: async () =>
      Array.isArray(payload) ? payload.map(SessionFromJSON) : SessionFromJSON(payload),
  };
};

const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
};

const fetchMock = vi.fn<typeof fetch>();
vi.stubGlobal("fetch", fetchMock);

beforeEach(() => {
  mocks.listRaw.mockReset().mockResolvedValue(apiRaw([]));
  mocks.getRaw.mockReset();
  mocks.deleteSession.mockReset().mockResolvedValue(undefined);
  mocks.fileRaw.mockReset();
  fetchMock.mockReset().mockImplementation(() =>
    Promise.resolve(
      new Response("[]", {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    ),
  );
});

describe("useSessions regressions", () => {
  it("keeps authentication tokens out of cookie and static-token download URLs", () => {
    localStorage.setItem("kimo_auth_token", "secret");
    localStorage.setItem("kimo_auth_token_ts", Date.now().toString());
    localStorage.setItem("kimo_current_user", JSON.stringify({ id: "user" }));
    const { result, unmount } = renderHook(() => useSessions());
    const cookieUrl = result.current.getSessionFileUrl("session id", "report final.json");
    expect(cookieUrl).toBe("/api/sessions/session%20id/files/report%20final.json");
    expect(new URL(cookieUrl, "http://localhost").searchParams.has("token")).toBe(false);

    localStorage.removeItem("kimo_current_user");
    const staticUrl = result.current.getSessionFileUrl("session id", "report final.json");
    expect(staticUrl).toBe(cookieUrl);
    expect(new URL(staticUrl, "http://localhost").searchParams.has("token")).toBe(false);
    expect(buildSessionFileUrl("session id", "report final.json")).not.toContain("token=");
    unmount();
  });

  it("encodes the sessionId in every shared session API URL", () => {
    expect(buildSessionApiUrl("a/b?c#d", "/ui-diagnostic")).toBe(
      "/api/sessions/a%2Fb%3Fc%23d/ui-diagnostic",
    );
    expect(buildSessionFileUrl("a b", "dir/file.txt")).toBe(
      "/api/sessions/a%20b/files/dir%2Ffile.txt",
    );
  });

  it("fetches every loaded page when a refresh needs more than 500 sessions", async () => {
    const calls: Array<{ limit: number; offset: number }> = [];
    const result = await fetchSessionPages(550, async (limit, offset) => {
      calls.push({ limit, offset });
      return Array.from({ length: limit }, (_, index) => makeSession(String(offset + index)));
    });
    expect(calls).toEqual([
      { limit: 500, offset: 0 },
      { limit: 50, offset: 500 },
    ]);
    expect(result.sessions).toHaveLength(550);
    expect(result.hasMore).toBe(true);
  });

  it("stops refreshing at a short page", async () => {
    const result = await fetchSessionPages(600, async () =>
      Array.from({ length: 20 }, (_, index) => makeSession(String(index))),
    );
    expect(result.sessions).toHaveLength(20);
    expect(result.hasMore).toBe(false);
  });

  it("deduplicates load-more results, including duplicates within one page", () => {
    const merged = mergeUniqueSessions(
      [makeSession("a")],
      [makeSession("a"), makeSession("b"), makeSession("b"), makeSession("c")],
    );
    expect(merged.map((session) => session.sessionId)).toEqual(["a", "b", "c"]);
  });

  it("discards a load-more response that finishes after a refresh", async () => {
    const initial = Array.from({ length: 100 }, (_, index) => makeWireSession(`old-${index}`));
    const oldPage = deferred<ReturnType<typeof apiRaw>>();
    mocks.listRaw
      .mockResolvedValueOnce(apiRaw(initial))
      .mockReturnValueOnce(oldPage.promise)
      .mockResolvedValueOnce(apiRaw([makeWireSession("fresh")]));
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(100));

    let loading!: Promise<void>;
    act(() => {
      loading = result.current.loadMoreSessions();
    });
    await act(async () => {
      await result.current.refreshSessions();
    });
    await act(async () => {
      oldPage.resolve(apiRaw([makeWireSession("stale")]));
      await loading;
    });
    expect(result.current.sessions.map((session) => session.sessionId)).toEqual(["fresh"]);
  });

  it("preserves background counters when streaming status arrives", () => {
    const session = makeSession("a");
    session.status = { ...session.status!, background_tasks: 4, background_interrupted: 2 };
    const next = mergeRuntimeStatus(session, {
      ...session.status!,
      state: "idle",
      seq: 2,
    });
    expect(next.status?.state).toBe("idle");
    expect(next.status?.background_tasks).toBe(4);
    expect(next.status?.background_interrupted).toBe(2);
  });

  it("applies runtime status to active and archived copies of a session", async () => {
    mocks.listRaw.mockResolvedValue(apiRaw([makeWireSession("shared")]));
    fetchMock.mockResolvedValueOnce(
      Response.json([makeWireSession("shared", true)]),
    );
    const { result } = renderHook(() => useSessions());
    await waitFor(() => {
      expect(result.current.sessions).toHaveLength(1);
      expect(result.current.archivedSessions).toHaveLength(1);
    });

    const status = {
      ...makeSession("shared").status!,
      state: "idle" as const,
      seq: 2,
    };
    act(() => result.current.applySessionStatus(status));
    expect(result.current.sessions[0].status?.state).toBe("idle");
    expect(result.current.archivedSessions[0].status?.state).toBe("idle");
    expect(result.current.sessions[0].status?.seq).toBe(2);
    expect(result.current.archivedSessions[0].status?.seq).toBe(2);
  });

  it("uses Content-Disposition to distinguish JSON files from directories", async () => {
    const directory = new Response("[]", {
      headers: { "Content-Type": "application/json" },
    });
    const jsonFile = new Response('{"ok":true}', {
      headers: {
        "Content-Type": "application/json",
        "Content-Disposition": "attachment; filename=data.json",
      },
    });
    expect(isDirectoryResponse(directory)).toBe(true);
    expect(isDirectoryResponse(jsonFile)).toBe(false);

    mocks.fileRaw.mockResolvedValue({ raw: jsonFile, value: async () => new Blob() });
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    await expect(result.current.getSessionFile("a", "data.json")).resolves.toBeInstanceOf(Blob);
  });

  it("maps archived nested status and its background counters", () => {
    const [session] = mapArchivedSessionList([
      {
        ...makeWireSession("archived", true),
        status: {
          session_id: "archived",
          state: "stopped",
          seq: 7,
          updated_at: "2026-01-01T00:00:00Z",
          background_tasks: 3,
          background_interrupted: 1,
        },
      },
    ]);
    expect(session.sessionId).toBe("archived");
    expect(session.status?.sessionId).toBe("archived");
    expect(session.status?.updatedAt).toBeInstanceOf(Date);
    expect(session.status?.background_tasks).toBe(3);
    expect(session.status?.background_interrupted).toBe(1);
  });

  it("discards archived load-more results from before a refresh", async () => {
    const initial = Array.from({ length: 100 }, (_, index) =>
      makeWireSession(`archived-${index}`, true),
    );
    const oldPage = deferred<Response>();
    fetchMock
      .mockResolvedValueOnce(Response.json(initial))
      .mockReturnValueOnce(oldPage.promise)
      .mockResolvedValueOnce(Response.json([makeWireSession("fresh", true)]));
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.archivedSessions).toHaveLength(100));

    let loading!: Promise<void>;
    act(() => {
      loading = result.current.loadMoreArchivedSessions();
    });
    await act(async () => {
      await result.current.refreshArchivedSessions();
    });
    await act(async () => {
      oldPage.resolve(Response.json([makeWireSession("stale", true)]));
      await loading;
    });
    expect(result.current.archivedSessions.map((session) => session.sessionId)).toEqual(["fresh"]);
  });

  it("discards an older archived refresh that finishes last", async () => {
    const first = deferred<Response>();
    fetchMock
      .mockReturnValueOnce(first.promise)
      .mockResolvedValueOnce(Response.json([makeWireSession("fresh", true)]));
    const { result } = renderHook(() => useSessions());
    await act(async () => {
      await result.current.refreshArchivedSessions();
    });
    expect(result.current.archivedSessions.map((session) => session.sessionId)).toEqual(["fresh"]);

    await act(async () => {
      first.resolve(Response.json([makeWireSession("stale", true)]));
      await first.promise;
    });
    expect(result.current.archivedSessions.map((session) => session.sessionId)).toEqual(["fresh"]);
  });

  it("preserves legal leading and trailing whitespace in paths", () => {
    expect(normalizeSessionPath(" report .json ")).toBe(" report .json ");
    expect(normalizeSessionPath("./nested/file.json")).toBe("nested/file.json");
    expect(normalizeSessionPath("/")).toBe(".");
  });

  it("safely reads non-JSON, empty, null, and JSON mutation errors", async () => {
    await expect(
      readMutationErrorDetail(new Response("gateway error", { status: 502 })),
    ).resolves.toBeNull();
    await expect(readMutationErrorDetail(new Response(null, { status: 409 }))).resolves.toBeNull();
    await expect(readMutationErrorDetail(new Response("null", { status: 500 }))).resolves.toBeNull();
    await expect(
      readMutationErrorDetail(new Response(JSON.stringify({ detail: "busy" }), { status: 409 })),
    ).resolves.toBe("busy");
  });

  it("handles a 409 with an empty body as a busy model update", async () => {
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 409 }));
    await expect(result.current.updateSessionModel("a", "model")).resolves.toBe(false);
  });

  it("commits one selection change when StrictMode replays deletion updaters", async () => {
    const archived = makeWireSession("archived", true);
    fetchMock.mockResolvedValueOnce(Response.json([archived]));
    mocks.getRaw.mockResolvedValue(apiRaw(archived));
    const selectionHistory: string[] = [];
    const wrapper = ({ children }: PropsWithChildren) => (
      <StrictMode>{children}</StrictMode>
    );
    const { result } = renderHook(
      () => {
        const state = useSessions();
        useEffect(() => {
          selectionHistory.push(state.selectedSessionId);
        }, [state.selectedSessionId]);
        return state;
      },
      { wrapper },
    );
    await waitFor(() => expect(result.current.archivedSessions).toHaveLength(1));
    act(() => result.current.selectSession("archived"));
    await waitFor(() => expect(result.current.selectedSessionId).toBe("archived"));
    const changesBeforeDelete = selectionHistory.length;

    await act(async () => {
      await result.current.deleteSession("archived");
    });
    expect(result.current.selectedSessionId).toBe("");
    expect(result.current.archivedSessions).toEqual([]);
    expect(selectionHistory.slice(changesBeforeDelete)).toEqual([""]);
  });

  it("discards a list refresh that finishes after a delete mutation", async () => {
    const stalePage = deferred<ReturnType<typeof apiRaw>>();
    mocks.listRaw
      .mockResolvedValueOnce(apiRaw([makeWireSession("a"), makeWireSession("b")]))
      .mockReturnValueOnce(stalePage.promise);
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(2));

    let refreshing!: Promise<void>;
    act(() => {
      refreshing = result.current.refreshSessions();
    });
    await act(async () => {
      await result.current.deleteSession("a");
    });
    expect(result.current.sessions.map((session) => session.sessionId)).toEqual(["b"]);

    await act(async () => {
      stalePage.resolve(apiRaw([makeWireSession("a"), makeWireSession("b")]));
      await refreshing;
    });
    expect(result.current.sessions.map((session) => session.sessionId)).toEqual(["b"]);
  });

  it("discards an archived refresh that finishes after a bulk delete", async () => {
    const stalePage = deferred<Response>();
    fetchMock
      .mockResolvedValueOnce(
        Response.json([makeWireSession("x", true), makeWireSession("y", true)]),
      )
      .mockReturnValueOnce(stalePage.promise);
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.archivedSessions).toHaveLength(2));

    let refreshing!: Promise<void>;
    act(() => {
      refreshing = result.current.refreshArchivedSessions();
    });
    await act(async () => {
      await result.current.bulkDeleteSessions(["x"]);
    });
    expect(result.current.archivedSessions.map((session) => session.sessionId)).toEqual(["y"]);

    await act(async () => {
      stalePage.resolve(
        Response.json([makeWireSession("x", true), makeWireSession("y", true)]),
      );
      await refreshing;
    });
    expect(result.current.archivedSessions.map((session) => session.sessionId)).toEqual(["y"]);
  });

  it("ignores a stale refreshSession response that finishes after a newer one", async () => {
    mocks.listRaw.mockResolvedValue(apiRaw([makeWireSession("s")]));
    const older = deferred<ReturnType<typeof apiRaw>>();
    mocks.getRaw
      .mockReturnValueOnce(older.promise)
      .mockResolvedValueOnce(apiRaw({ ...makeWireSession("s"), title: "new" }));
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(1));

    let staleRefresh!: Promise<SessionWithBackground | null>;
    act(() => {
      staleRefresh = result.current.refreshSession("s");
    });
    await act(async () => {
      await result.current.refreshSession("s");
    });
    expect(result.current.sessions[0].title).toBe("new");

    await act(async () => {
      older.resolve(apiRaw({ ...makeWireSession("s"), title: "old" }));
      await staleRefresh;
    });
    expect(result.current.sessions[0].title).toBe("new");
  });

  it("does not reinsert a deleted session from an in-flight refreshSession", async () => {
    mocks.listRaw.mockResolvedValue(apiRaw([makeWireSession("s")]));
    const pending = deferred<ReturnType<typeof apiRaw>>();
    mocks.getRaw.mockReturnValueOnce(pending.promise);
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(1));

    let refresh!: Promise<SessionWithBackground | null>;
    act(() => {
      refresh = result.current.refreshSession("s");
    });
    await act(async () => {
      await result.current.deleteSession("s");
    });
    expect(result.current.sessions).toEqual([]);

    await act(async () => {
      pending.resolve(apiRaw(makeWireSession("s")));
      await refresh;
    });
    expect(result.current.sessions).toEqual([]);
  });

  it("keeps a selection made while a delete is in flight", async () => {
    mocks.listRaw.mockResolvedValue(
      apiRaw([makeWireSession("a"), makeWireSession("b"), makeWireSession("c")]),
    );
    const pendingDelete = deferred<void>();
    mocks.deleteSession.mockReturnValueOnce(pendingDelete.promise);
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(3));

    act(() => result.current.selectSession("a"));
    let deleting!: Promise<boolean>;
    act(() => {
      deleting = result.current.deleteSession("a");
    });
    act(() => result.current.selectSession("c"));
    await act(async () => {
      pendingDelete.resolve(undefined);
      await deleting;
    });
    expect(result.current.selectedSessionId).toBe("c");
  });

  it("discards a pre-archive GET that lands after the archived copy arrived", async () => {
    const freshArchived = { ...makeWireSession("s", true), title: "fresh" };
    const staleGet = { ...makeWireSession("s", true), title: "stale" };
    mocks.listRaw.mockResolvedValue(apiRaw([makeWireSession("s")]));
    fetchMock
      .mockResolvedValueOnce(Response.json([])) // initial archived load
      .mockResolvedValueOnce(Response.json({})) // PATCH archive
      .mockResolvedValueOnce(Response.json([freshArchived])); // archived refresh
    const pending = deferred<ReturnType<typeof apiRaw>>();
    mocks.getRaw.mockReturnValueOnce(pending.promise);
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(1));

    // The GET starts before the archive.
    let refresh!: Promise<SessionWithBackground | null>;
    act(() => {
      refresh = result.current.refreshSession("s");
    });
    await act(async () => {
      await result.current.archiveSession("s");
    });
    expect(result.current.sessions).toEqual([]);
    expect(result.current.archivedSessions.map((s) => s.title)).toEqual(["fresh"]);

    // The pre-archive GET lands afterwards: the per-session generation bump
    // must discard it instead of overwriting the fresh archived copy.
    await act(async () => {
      pending.resolve(apiRaw(staleGet));
      await refresh;
    });
    expect(result.current.sessions).toEqual([]);
    expect(result.current.archivedSessions.map((s) => s.title)).toEqual(["fresh"]);
  });

  it("discards a pre-bulk-archive GET that lands after the archived copy arrived", async () => {
    const freshArchived = { ...makeWireSession("s", true), title: "fresh" };
    const staleGet = { ...makeWireSession("s", true), title: "stale" };
    mocks.listRaw.mockResolvedValue(apiRaw([makeWireSession("s")]));
    fetchMock
      .mockResolvedValueOnce(Response.json([])) // initial archived load
      .mockResolvedValueOnce(Response.json({})) // PATCH archive
      .mockResolvedValueOnce(Response.json([freshArchived])); // archived refresh
    const pending = deferred<ReturnType<typeof apiRaw>>();
    mocks.getRaw.mockReturnValueOnce(pending.promise);
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(1));

    let refresh!: Promise<SessionWithBackground | null>;
    act(() => {
      refresh = result.current.refreshSession("s");
    });
    await act(async () => {
      await result.current.bulkArchiveSessions(["s"]);
    });
    expect(result.current.sessions).toEqual([]);
    expect(result.current.archivedSessions.map((s) => s.title)).toEqual(["fresh"]);

    await act(async () => {
      pending.resolve(apiRaw(staleGet));
      await refresh;
    });
    expect(result.current.sessions).toEqual([]);
    expect(result.current.archivedSessions.map((s) => s.title)).toEqual(["fresh"]);
  });

  it("discards a pre-unarchive GET that lands after the session rejoined the active list", async () => {
    const staleGet = { ...makeWireSession("s"), title: "stale" };
    const fresh = { ...makeWireSession("s"), title: "fresh" };
    mocks.listRaw
      .mockResolvedValueOnce(apiRaw([])) // initial active load
      .mockResolvedValue(apiRaw([fresh])); // unarchive's refreshSessions
    fetchMock.mockResolvedValueOnce(Response.json([makeWireSession("s", true)]));
    const pending = deferred<ReturnType<typeof apiRaw>>();
    mocks.getRaw.mockReturnValueOnce(pending.promise);
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.archivedSessions).toHaveLength(1));

    // The GET starts while "s" is still archived.
    let refresh!: Promise<SessionWithBackground | null>;
    act(() => {
      refresh = result.current.refreshSession("s");
    });
    await act(async () => {
      await result.current.unarchiveSession("s");
    });
    // refreshSessions inside unarchiveSession put the fresh copy back.
    expect(result.current.sessions.map((s) => s.title)).toEqual(["fresh"]);

    // The stale pre-unarchive GET must not overwrite the fresh copy.
    await act(async () => {
      pending.resolve(apiRaw(staleGet));
      await refresh;
    });
    expect(result.current.sessions.map((s) => s.title)).toEqual(["fresh"]);
    expect(result.current.archivedSessions).toEqual([]);
  });

  it("discards a pre-bulk-unarchive GET that lands after the refresh", async () => {
    const staleGet = { ...makeWireSession("s"), title: "stale" };
    const fresh = { ...makeWireSession("s"), title: "fresh" };
    mocks.listRaw
      .mockResolvedValueOnce(apiRaw([])) // initial active load
      .mockResolvedValue(apiRaw([fresh])); // bulk unarchive's refreshSessions
    fetchMock.mockResolvedValueOnce(Response.json([makeWireSession("s", true)]));
    const pending = deferred<ReturnType<typeof apiRaw>>();
    mocks.getRaw.mockReturnValueOnce(pending.promise);
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.archivedSessions).toHaveLength(1));

    let refresh!: Promise<SessionWithBackground | null>;
    act(() => {
      refresh = result.current.refreshSession("s");
    });
    await act(async () => {
      await result.current.bulkUnarchiveSessions(["s"]);
    });
    expect(result.current.sessions.map((s) => s.title)).toEqual(["fresh"]);

    await act(async () => {
      pending.resolve(apiRaw(staleGet));
      await refresh;
    });
    expect(result.current.sessions.map((s) => s.title)).toEqual(["fresh"]);
    expect(result.current.archivedSessions).toEqual([]);
  });

  it("keeps a selection made while an archive is in flight", async () => {
    mocks.listRaw.mockResolvedValue(
      apiRaw([makeWireSession("a"), makeWireSession("x"), makeWireSession("b")]),
    );
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(3));

    const patch = deferred<Response>();
    fetchMock.mockReturnValueOnce(patch.promise);
    act(() => result.current.selectSession("a"));
    let archiving!: Promise<boolean>;
    act(() => {
      archiving = result.current.archiveSession("a");
    });
    act(() => result.current.selectSession("b"));
    await act(async () => {
      patch.resolve(Response.json({}));
      await archiving;
    });
    expect(result.current.selectedSessionId).toBe("b");
  });

  it("clears selection instead of opening an active session when bulk-deleting an archived-only selection", async () => {
    mocks.listRaw.mockResolvedValue(apiRaw([makeWireSession("active-1")]));
    fetchMock.mockResolvedValueOnce(
      Response.json([makeWireSession("archived-1", true)]),
    );
    mocks.getRaw.mockResolvedValue(apiRaw(makeWireSession("archived-1", true)));
    const { result } = renderHook(() => useSessions());
    await waitFor(() => {
      expect(result.current.sessions).toHaveLength(1);
      expect(result.current.archivedSessions).toHaveLength(1);
    });

    act(() => result.current.selectSession("archived-1"));
    await waitFor(() => expect(result.current.selectedSessionId).toBe("archived-1"));

    await act(async () => {
      await result.current.bulkDeleteSessions(["archived-1"]);
    });
    expect(result.current.selectedSessionId).toBe("");
    expect(result.current.sessions.map((session) => session.sessionId)).toEqual(["active-1"]);
    expect(result.current.archivedSessions).toEqual([]);
  });

  it("falls back to the next active session when bulk-deleting the selected active session", async () => {
    mocks.listRaw.mockResolvedValue(
      apiRaw([makeWireSession("a"), makeWireSession("b"), makeWireSession("c")]),
    );
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(3));

    act(() => result.current.selectSession("a"));
    await waitFor(() => expect(result.current.selectedSessionId).toBe("a"));

    await act(async () => {
      await result.current.bulkDeleteSessions(["a"]);
    });
    // The deleted session was in the pre-delete active list, so the
    // selection falls back to the next remaining session, not to "".
    expect(result.current.selectedSessionId).toBe("b");
    expect(result.current.sessions.map((session) => session.sessionId)).toEqual(["b", "c"]);
  });
});

describe("useSessions low-priority triage fixes", () => {
  it("surfaces an archived refresh failure as a visible error", async () => {
    fetchMock.mockRejectedValue(new Error("archived down"));
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.error).toBe("archived down"));
  });

  it("surfaces an archived load-more failure as a visible error", async () => {
    const fullPage = Array.from({ length: 100 }, (_, index) =>
      makeWireSession(`arch-${index}`, true),
    );
    fetchMock.mockImplementationOnce(() =>
      Promise.resolve(
        new Response(JSON.stringify(fullPage), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      ),
    );
    const { result } = renderHook(() => useSessions());
    // hasMoreArchivedSessions starts out true, so wait for the initial load
    // itself, not the flag.
    await waitFor(() =>
      expect(result.current.archivedSessions).toHaveLength(100),
    );
    expect(result.current.isLoadingArchived).toBe(false);

    fetchMock.mockRejectedValueOnce(new Error("archive page down"));
    await act(async () => {
      await result.current.loadMoreArchivedSessions();
    });

    expect(result.current.error).toBe("archive page down");
  });

  it("debounces search refreshes instead of firing one request per keystroke", async () => {
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(mocks.listRaw).toHaveBeenCalledTimes(1));

    act(() => result.current.setSearchQuery("a"));
    act(() => result.current.setSearchQuery("ab"));
    act(() => result.current.setSearchQuery("abc"));

    // Within the debounce window no extra request has gone out.
    expect(mocks.listRaw).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(mocks.listRaw).toHaveBeenCalledTimes(2), {
      timeout: 2000,
    });
    expect(mocks.listRaw.mock.calls[1]?.[0]).toMatchObject({ q: "abc" });
  });

  it("keeps isLoading true until a refresh and a mutation both finish", async () => {
    const gate = deferred<ReturnType<typeof apiRaw>>();
    mocks.listRaw.mockImplementationOnce(() => gate.promise);
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.isLoading).toBe(true));

    // A mutation that finishes while the refresh is still in flight must not
    // clear the shared loading flag.
    await act(async () => {
      await result.current.deleteSession("gone");
    });
    expect(result.current.isLoading).toBe(true);

    await act(async () => {
      gate.resolve(apiRaw([]));
      await gate.promise;
    });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
  });
});

describe("useSessions generateTitle response shape", () => {
  // Mount fires its own fetches (archived list); let them drain so the
  // once-mock below is consumed by the generate-title POST, not by mount.
  const settleMount = async () => {
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    await act(async () => undefined);
    fetchMock.mockClear();
  };

  it("returns the title when the response body has a string title", async () => {
    mocks.getRaw.mockResolvedValue(apiRaw(makeWireSession("s")));
    const { result, unmount } = renderHook(() => useSessions());
    await settleMount();
    fetchMock.mockResolvedValueOnce(Response.json({ title: "auto-name" }));

    let title: string | null = null;
    await act(async () => {
      title = await result.current.generateTitle("s");
    });
    expect(title).toBe("auto-name");
    expect(fetchMock).toHaveBeenCalledTimes(1);
    unmount();
  });

  it("returns null and reports when the response title is not a string", async () => {
    const { toast } = await import("sonner");
    const { result, unmount } = renderHook(() => useSessions());
    await settleMount();
    fetchMock.mockResolvedValueOnce(Response.json({ title: 42 }));

    let title: string | null = "placeholder";
    await act(async () => {
      title = await result.current.generateTitle("s");
    });
    expect(title).toBeNull();
    expect(toast.error).toHaveBeenCalled();
    // The malformed body must not trigger a follow-up refresh.
    expect(mocks.getRaw).not.toHaveBeenCalled();
    unmount();
  });

  it("returns null and reports when the response body is not an object", async () => {
    const { toast } = await import("sonner");
    const { result, unmount } = renderHook(() => useSessions());
    await settleMount();
    fetchMock.mockResolvedValueOnce(Response.json("plain-string"));

    let title: string | null = "placeholder";
    await act(async () => {
      title = await result.current.generateTitle("s");
    });
    expect(title).toBeNull();
    expect(toast.error).toHaveBeenCalled();
    unmount();
  });
});
