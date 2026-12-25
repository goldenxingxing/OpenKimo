import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { SessionFromJSON } from "../lib/api/models/Session";
import {
  isNewerStatus,
  mergeRuntimeStatus,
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
      uploadSessionFileApiSessionsSessionIdFilesPost: vi.fn(),
    },
  },
}));

vi.mock("sonner", () => ({ toast: { error: vi.fn() } }));

const fetchMock = vi.fn<typeof fetch>();
vi.stubGlobal("fetch", fetchMock);

const makeWireSession = (
  sessionId: string,
  {
    archived = false,
    state = "idle",
    seq = 1,
    updatedAt = "2026-01-01T00:00:00Z",
  }: { archived?: boolean; state?: string; seq?: number; updatedAt?: string } = {},
) => ({
  session_id: sessionId,
  title: sessionId,
  last_updated: updatedAt,
  is_running: state === "busy",
  status: {
    session_id: sessionId,
    state,
    seq,
    updated_at: updatedAt,
  },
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
      Array.isArray(payload)
        ? payload.map(SessionFromJSON)
        : SessionFromJSON(payload),
  };
};

const sessionIdsOf = (list: SessionWithBackground[]) =>
  list.map((s) => s.sessionId);

const flushArchived = () =>
  Response.json([makeWireSession("arch-1", { archived: true })]);

describe("useSessions OCR fixes (pkg_035)", () => {
  beforeEach(() => {
    mocks.listRaw
      .mockReset()
      .mockResolvedValue(
        apiRaw([makeWireSession("a"), makeWireSession("b"), makeWireSession("c")]),
      );
    mocks.getRaw.mockReset();
    mocks.deleteSession.mockReset().mockResolvedValue(undefined);
    mocks.fileRaw.mockReset();
    fetchMock.mockReset().mockImplementation(async (input, init) => {
      const url = String(input);
      if (init?.method && init.method !== "GET") {
        return Response.json({});
      }
      if (url.includes("archived=true")) {
        return flushArchived();
      }
      return Response.json([]);
    });
  });

  it("C0430: a failed fork rejects to the caller without setting global error", async () => {
    fetchMock.mockImplementation(async (input, init) => {
      const url = String(input);
      if (init?.method === "POST" && url.endsWith("/fork")) {
        return new Response(JSON.stringify({ detail: "cannot fork" }), {
          status: 409,
          headers: { "Content-Type": "application/json" },
        });
      }
      return Response.json([]);
    });

    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(3));

    await act(async () => {
      await expect(result.current.forkSession("a", 1)).rejects.toThrow(
        "cannot fork",
      );
    });

    expect(result.current.error).toBeNull();
  });

  it("C0430: getSessionFile failures do not set the global error", async () => {
    mocks.fileRaw.mockRejectedValue(new Error("boom"));

    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(3));

    await act(async () => {
      await expect(result.current.getSessionFile("a", "x.txt")).rejects.toThrow(
        "boom",
      );
    });

    expect(result.current.error).toBeNull();
  });

  it("C1810: back-to-back deletions never select a session deleted in the same batch", async () => {
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(3));

    act(() => {
      result.current.selectSession("a");
    });
    expect(result.current.selectedSessionId).toBe("a");

    await act(async () => {
      await result.current.deleteSession("a");
      await result.current.deleteSession("b");
    });

    expect(result.current.selectedSessionId).toBe("c");
    expect(sessionIdsOf(result.current.sessions)).toEqual(["c"]);
  });

  it("C1811: loadMoreSessions pages by consumed server rows, not list length", async () => {
    const page = Array.from({ length: 100 }, (_, i) => makeWireSession(`s${i}`));
    mocks.listRaw
      .mockReset()
      .mockResolvedValueOnce(apiRaw(page))
      .mockResolvedValueOnce(apiRaw([makeWireSession("s100")]));

    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(100));
    expect(mocks.listRaw).toHaveBeenCalledTimes(1);

    // A created session is prepended and is not a server window row.
    await act(async () => {
      await result.current.createSession("/work");
    });
    expect(result.current.sessions).toHaveLength(101);

    await act(async () => {
      await result.current.loadMoreSessions();
    });

    expect(mocks.listRaw).toHaveBeenCalledTimes(2);
    expect(mocks.listRaw.mock.calls[1][0]).toMatchObject({ limit: 100, offset: 100 });
    expect(sessionIdsOf(result.current.sessions)).toContain("s100");
  });

  it("C1812: stale responses from the previous query are discarded, loadMore waits for the new query", async () => {
    const page = Array.from({ length: 100 }, (_, i) => makeWireSession(`s${i}`));
    mocks.listRaw
      .mockReset()
      .mockResolvedValueOnce(apiRaw(page))
      .mockResolvedValueOnce(apiRaw([makeWireSession("s100")]));

    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(100));

    let releaseStale: () => void = () => undefined;
    const stale = new Promise<void>((resolve) => {
      releaseStale = resolve;
    });
    mocks.listRaw
      .mockReset()
      .mockImplementationOnce(async () => {
        await stale;
        return apiRaw([makeWireSession("stale-row")]);
      })
      .mockResolvedValue(apiRaw([]));

    // Start an in-flight refresh for the old query.
    act(() => {
      result.current.refreshSessions().catch(() => undefined);
    });
    await waitFor(() => expect(mocks.listRaw).toHaveBeenCalledTimes(1));

    // The query changes: the debounced refresh starts in 300 ms.
    act(() => {
      result.current.setSearchQuery("new-query");
    });

    // loadMoreSessions must not page the previous query while pending.
    const callsAfterQueryChange = mocks.listRaw.mock.calls.length;
    await act(async () => {
      await result.current.loadMoreSessions();
    });
    expect(mocks.listRaw.mock.calls.length).toBe(callsAfterQueryChange);

    // The old-query response lands late and must not be committed.
    await act(async () => {
      releaseStale();
      await Promise.resolve();
    });
    expect(sessionIdsOf(result.current.sessions)).not.toContain("stale-row");
  });

  it("C1813: an older status snapshot cannot overwrite a newer one", () => {
    const busy = {
      sessionId: "a",
      state: "busy",
      seq: 1,
      updatedAt: new Date("2026-01-01T00:00:00Z"),
    } as SessionWithBackground["status"] & { sessionId: string };
    const idle = {
      sessionId: "a",
      state: "idle",
      seq: 2,
      updatedAt: new Date("2026-01-01T00:00:05Z"),
    } as SessionWithBackground["status"] & { sessionId: string };

    expect(isNewerStatus(busy, idle as never)).toBe(false);
    expect(isNewerStatus(idle, busy as never)).toBe(true);

    const session = {
      sessionId: "a",
      title: "a",
      lastUpdated: new Date(),
      status: idle,
    } as unknown as SessionWithBackground;
    const merged = mergeRuntimeStatus(session, busy as never);
    expect(merged.status?.state).toBe("idle");
  });

  it("C1813: list and single-session refreshes keep the status delivered by the stream", async () => {
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(3));

    act(() => {
      result.current.applySessionStatus({
        sessionId: "a",
        state: "idle",
        seq: 5,
        updatedAt: new Date("2026-01-01T00:00:10Z"),
        workerId: null,
      } as never);
    });
    expect(result.current.sessions[0].status?.state).toBe("idle");

    // A refresh returns the older busy snapshot.
    await act(async () => {
      await result.current.refreshSessions();
    });
    expect(result.current.sessions[0].status?.state).toBe("idle");

    mocks.getRaw.mockResolvedValue(
      apiRaw(makeWireSession("a", { state: "busy", seq: 4 })),
    );
    await act(async () => {
      await result.current.refreshSession("a");
    });
    const refreshed = result.current.sessions.find((s) => s.sessionId === "a");
    expect(refreshed?.status?.state).toBe("idle");
  });
});
