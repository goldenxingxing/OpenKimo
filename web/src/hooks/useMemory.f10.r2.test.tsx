import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Candidate, PersistentEntry, RecentSummary } from "./useMemory";
import { useCandidates, usePersistentMemory, useRecentSummaries } from "./useMemory";

const fetchMock = vi.fn<typeof fetch>();
vi.stubGlobal("fetch", fetchMock);

const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
};

const candidate = (id: string): Candidate => ({
  id,
  kind: "user",
  content: id,
  key: null,
  created_at: 1,
  session_id: null,
});

const entry = (id: string): PersistentEntry => ({
  id,
  kind: "user",
  content: id,
  created_at: 1,
  updated_at: null,
});

const summary = (id: string): RecentSummary => ({
  id,
  session_id: "s1",
  created_at: 1,
  trigger: "manual",
  summary: id,
  work_dir: null,
});

beforeEach(() => {
  fetchMock.mockReset();
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("useMemory refresh ordering", () => {
  it("R557 keeps only the latest candidate refresh result and error state", async () => {
    const first = deferred<Response>();
    const second = deferred<Response>();
    fetchMock
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);

    const { result } = renderHook(() => useCandidates());
    expect(fetchMock).toHaveBeenCalledTimes(1);

    let refreshCall!: Promise<void>;
    act(() => {
      refreshCall = result.current.refresh();
    });

    await act(async () => {
      second.resolve(Response.json([candidate("new")]));
      await refreshCall;
    });
    expect(result.current.candidates.map((c) => c.id)).toEqual(["new"]);
    expect(result.current.loading).toBe(false);

    await act(async () => {
      first.reject(new Error("stale failure"));
      await first.promise.catch(() => undefined);
    });
    expect(result.current.candidates.map((c) => c.id)).toEqual(["new"]);
    expect(result.current.error).toBeNull();
    expect(result.current.loading).toBe(false);
  });

  it("R557 keeps only the latest persistent memory refresh result", async () => {
    const first = deferred<Response>();
    const second = deferred<Response>();
    fetchMock
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);

    const { result } = renderHook(() => usePersistentMemory());
    let refreshCall!: Promise<void>;
    act(() => {
      refreshCall = result.current.refresh();
    });

    await act(async () => {
      second.resolve(Response.json([entry("new-entry")]));
      await refreshCall;
    });
    await act(async () => {
      first.resolve(Response.json([entry("old-entry")]));
      await first.promise;
    });

    expect(result.current.entries.map((e) => e.id)).toEqual(["new-entry"]);
    expect(result.current.loading).toBe(false);
  });

  it("R557 keeps only the latest recent summary refresh result", async () => {
    const first = deferred<Response>();
    const second = deferred<Response>();
    fetchMock
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);

    const { result } = renderHook(() => useRecentSummaries());
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    let refreshCall!: Promise<void>;
    act(() => {
      refreshCall = result.current.refresh();
    });
    await act(async () => {
      second.resolve(Response.json([summary("new-summary")]));
      await refreshCall;
    });
    await act(async () => {
      first.resolve(Response.json([summary("old-summary")]));
      await first.promise;
    });

    expect(result.current.items.map((item) => item.id)).toEqual(["new-summary"]);
    expect(result.current.loading).toBe(false);
  });
});
