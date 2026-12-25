import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SessionFromJSON } from "../lib/api/models/Session";
import { useSessions } from "./useSessions";

const mocks = vi.hoisted(() => ({
  listRaw: vi.fn(),
  getRaw: vi.fn(),
}));

vi.mock("../lib/apiClient", () => ({
  apiClient: {
    sessions: {
      listSessionsApiSessionsGetRaw: mocks.listRaw,
      getSessionApiSessionsSessionIdGetRaw: mocks.getRaw,
    },
  },
}));

vi.mock("sonner", () => ({ toast: { error: vi.fn() } }));

const fetchMock = vi.fn<typeof fetch>();
vi.stubGlobal("fetch", fetchMock);

const makeWireSession = (sessionId: string) => ({
  session_id: sessionId,
  title: sessionId,
  last_updated: "2026-01-01T00:00:00Z",
  is_running: false,
  status: null,
  work_dir: "/work",
  session_dir: `/sessions/${sessionId}`,
  archived: false,
});

const apiListRaw = (limit: number, offset = 0) => {
  const payload = Array.from({ length: limit }, (_, i) =>
    makeWireSession(`srv-${offset + i}`),
  );
  const raw = new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
  return {
    raw,
    value: async () => payload.map(SessionFromJSON),
  };
};

beforeEach(() => {
  mocks.listRaw
    .mockReset()
    .mockImplementation(async ({ limit = 100, offset = 0 }) =>
      apiListRaw(limit, offset),
    );
  mocks.getRaw.mockReset().mockImplementation(async ({ sessionId }) => {
    const payload = makeWireSession(sessionId);
    const raw = new Response(JSON.stringify(payload), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
    return { raw, value: async () => SessionFromJSON(payload) };
  });
  fetchMock.mockReset().mockImplementation(async (input) => {
    const url = String(input);
    if (url.endsWith("/fork")) {
      return Response.json(makeWireSession("forked-1"));
    }
    if (url.endsWith("/api/sessions/")) {
      return Response.json(makeWireSession("created-1"));
    }
    return Response.json([]);
  });
});

afterEach(() => {
  cleanup();
});

describe("useSessions loadedCountRef tracking on inserts", () => {
  it("R561 bumps target refresh count on create, fork, and refreshSession inserts", async () => {
    const { result } = renderHook(() => useSessions());
    await waitFor(() => expect(result.current.sessions).toHaveLength(100));

    await act(async () => {
      await result.current.createSession();
    });
    expect(result.current.sessions).toHaveLength(101);

    await act(async () => {
      await result.current.refreshSessions();
    });
    expect(mocks.listRaw).toHaveBeenLastCalledWith(
      expect.objectContaining({ limit: 101 }),
    );
    expect(result.current.sessions.length).toBeGreaterThanOrEqual(100);

    // Reset visible list to 101 known rows before the next insert.
    await act(async () => {
      await result.current.refreshSessions();
    });
    expect(result.current.sessions).toHaveLength(101);

    await act(async () => {
      await result.current.forkSession("srv-0", 0);
    });
    expect(result.current.sessions).toHaveLength(102);

    // Forking an already-present session must not double-count.
    await act(async () => {
      await result.current.forkSession("srv-0", 0);
    });
    expect(result.current.sessions).toHaveLength(102);

    await act(async () => {
      await result.current.refreshSessions();
    });
    expect(mocks.listRaw).toHaveBeenLastCalledWith(
      expect.objectContaining({ limit: 102 }),
    );
    expect(result.current.sessions).toHaveLength(102);

    await act(async () => {
      await result.current.refreshSession("external-new");
    });
    expect(result.current.sessions).toHaveLength(103);

    await act(async () => {
      await result.current.refreshSessions();
    });
    expect(mocks.listRaw).toHaveBeenLastCalledWith(
      expect.objectContaining({ limit: 103 }),
    );
  });
});
