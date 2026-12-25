import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { SessionFromJSON } from "../lib/api/models/Session";
import { useSessions, type SessionWithBackground } from "./useSessions";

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

const fetchMock = vi.fn<typeof fetch>();
vi.stubGlobal("fetch", fetchMock);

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
      Array.isArray(payload)
        ? payload.map(SessionFromJSON)
        : SessionFromJSON(payload),
  };
};

const sessionIdsOf = (list: SessionWithBackground[]) =>
  list.map((s) => s.sessionId);

describe("bulk session mutations partial failure", () => {
  beforeEach(() => {
    mocks.listRaw
      .mockReset()
      .mockResolvedValue(
        apiRaw([makeWireSession("a"), makeWireSession("b"), makeWireSession("c")]),
      );
    mocks.getRaw.mockReset();
    mocks.deleteSession.mockReset().mockResolvedValue(undefined);
    mocks.fileRaw.mockReset();
    fetchMock.mockReset().mockResolvedValue(
      new Response("[]", {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
  });

  it("bulkArchiveSessions rejects on partial non-2xx while applying the successful ones", async () => {
    fetchMock.mockImplementation(async (input, init) => {
      const url = String(input);
      if (init?.method === "PATCH" && url.endsWith("/api/sessions/b")) {
        return new Response("server error", { status: 500 });
      }
      return new Response("[]", {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(3));

    let error: unknown = null;
    await act(async () => {
      try {
        await result.current.bulkArchiveSessions(["a", "b", "c"]);
      } catch (err) {
        error = err;
      }
    });

    expect(error).toBeInstanceOf(Error);
    expect((error as Error).message).toContain("1");
    expect((error as Error).message).toContain("3");
    // Successful archives are still reflected in local state.
    expect(sessionIdsOf(result.current.sessions)).toEqual(["b"]);
  });

  it("bulkArchiveSessions resolves with the count when all requests succeed", async () => {
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(3));

    let count = 0;
    await act(async () => {
      count = await result.current.bulkArchiveSessions(["a", "c"]);
    });

    expect(count).toBe(2);
    expect(sessionIdsOf(result.current.sessions)).toEqual(["b"]);
  });

  it("bulkUnarchiveSessions rejects on partial failure", async () => {
    mocks.listRaw.mockResolvedValue(apiRaw([]));
    fetchMock.mockImplementation(async (input, init) => {
      const url = String(input);
      if (init?.method !== "PATCH" && url.includes("archived=true")) {
        return Response.json([
          makeWireSession("a", true),
          makeWireSession("b", true),
        ]);
      }
      if (init?.method === "PATCH" && url.endsWith("/api/sessions/b")) {
        return new Response("forbidden", { status: 403 });
      }
      return Response.json([]);
    });

    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.archivedSessions).toHaveLength(2));

    let rejected = false;
    await act(async () => {
      await result.current.bulkUnarchiveSessions(["a", "b"]).catch(() => {
        rejected = true;
        return 0;
      });
    });

    expect(rejected).toBe(true);
    expect(sessionIdsOf(result.current.archivedSessions)).toEqual(["b"]);
  });

  it("bulkDeleteSessions rejects on partial failure", async () => {
    fetchMock.mockImplementation(async (input, init) => {
      const url = String(input);
      if (init?.method === "DELETE" && url.endsWith("/api/sessions/c")) {
        return new Response("conflict", { status: 409 });
      }
      return Response.json([]);
    });

    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(3));

    let rejected = false;
    await act(async () => {
      await result.current.bulkDeleteSessions(["a", "c"]).catch(() => {
        rejected = true;
        return 0;
      });
    });

    expect(rejected).toBe(true);
    expect(sessionIdsOf(result.current.sessions)).toEqual(["b", "c"]);
  });
});
