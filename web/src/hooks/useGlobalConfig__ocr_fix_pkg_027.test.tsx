import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { GlobalConfig } from "@/lib/api/models";
import { useGlobalConfig } from "./useGlobalConfig";

const mocks = vi.hoisted(() => ({
  getConfig: vi.fn(),
  updateConfig: vi.fn(),
}));

vi.mock("@/lib/apiClient", () => ({
  apiClient: {
    config: {
      getGlobalConfigApiConfigGet: mocks.getConfig,
      updateGlobalConfigApiConfigPatch: mocks.updateConfig,
    },
  },
}));

const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
};

const makeConfig = (defaultModel: string): GlobalConfig =>
  ({ defaultModel }) as unknown as GlobalConfig;

beforeEach(() => {
  mocks.getConfig.mockReset();
  mocks.updateConfig.mockReset();
  vi.spyOn(console, "error").mockImplementation(() => undefined);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("useGlobalConfig OCR fix pkg_027", () => {
  it("C2205 clears isLoading when a quiet refresh supersedes a non-quiet refresh", async () => {
    const initial = deferred<GlobalConfig>();
    const pendingRefresh = deferred<GlobalConfig>();
    const quietRefresh = deferred<GlobalConfig>();
    mocks.getConfig
      .mockReturnValueOnce(initial.promise)
      .mockReturnValueOnce(pendingRefresh.promise)
      .mockReturnValueOnce(quietRefresh.promise);

    let now = 1_000_000;
    const nowSpy = vi.spyOn(Date, "now").mockImplementation(() => now);

    const { result } = renderHook(() => useGlobalConfig());
    await act(async () => {
      initial.resolve(makeConfig("model-initial"));
      await initial.promise;
    });

    let nonQuietCall!: Promise<void>;
    act(() => {
      nonQuietCall = result.current.refresh();
    });
    expect(result.current.isLoading).toBe(true);

    // Focus triggers a quiet refresh that supersedes the pending non-quiet one.
    now += 5_000;
    nowSpy.mockImplementation(() => now);
    act(() => {
      window.dispatchEvent(new Event("focus"));
    });
    expect(mocks.getConfig).toHaveBeenCalledTimes(3);

    await act(async () => {
      quietRefresh.resolve(makeConfig("model-quiet"));
      await quietRefresh.promise;
    });
    expect(result.current.config?.defaultModel).toBe("model-quiet");

    await act(async () => {
      pendingRefresh.resolve(makeConfig("model-stale"));
      await nonQuietCall;
    });
    expect(result.current.config?.defaultModel).toBe("model-quiet");
    expect(result.current.isLoading).toBe(false);
  });

  it("C0419 clears a stale error when the concurrent update succeeds", async () => {
    const initial = deferred<GlobalConfig>();
    const failingRefresh = deferred<GlobalConfig>();
    const pendingUpdate = deferred<{ config: GlobalConfig }>();
    mocks.getConfig
      .mockReturnValueOnce(initial.promise)
      .mockReturnValueOnce(failingRefresh.promise);
    mocks.updateConfig.mockReturnValueOnce(pendingUpdate.promise);

    const { result } = renderHook(() => useGlobalConfig());
    await act(async () => {
      initial.resolve(makeConfig("model-initial"));
      await initial.promise;
    });

    mocks.getConfig.mockReturnValueOnce(
      Promise.resolve(makeConfig("model-reconciled")),
    );
    let updateCall!: Promise<unknown>;
    act(() => {
      updateCall = result.current
        .update({ defaultModel: "model-updated" })
        .catch(() => undefined);
    });
    let refreshCall!: Promise<void>;
    act(() => {
      refreshCall = result.current.refresh();
    });

    await act(async () => {
      failingRefresh.reject(new Error("refresh boom"));
      await refreshCall;
    });
    expect(result.current.error).toBe("refresh boom");

    await act(async () => {
      pendingUpdate.resolve({ config: makeConfig("model-updated") });
      await updateCall;
    });
    expect(result.current.config?.defaultModel).toBe("model-updated");
    expect(result.current.error).toBeNull();
  });

  it("C1800 reconciles config after a failed update without dropping the error", async () => {
    const initial = deferred<GlobalConfig>();
    mocks.getConfig.mockReturnValueOnce(initial.promise);

    const { result } = renderHook(() => useGlobalConfig());
    await act(async () => {
      initial.resolve(makeConfig("model-initial"));
      await initial.promise;
    });

    mocks.getConfig.mockReturnValueOnce(
      Promise.resolve(makeConfig("model-server")),
    );
    mocks.updateConfig.mockRejectedValueOnce(new Error("worker restart failed"));

    await act(async () => {
      await result.current
        .update({ defaultModel: "model-updated" })
        .catch(() => undefined);
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(mocks.getConfig).toHaveBeenCalledTimes(2);
    expect(result.current.config?.defaultModel).toBe("model-server");
    expect(result.current.error).toBe("worker restart failed");
  });

  it("C1799 broadcasts updates to other hook instances in the same window", async () => {
    mocks.getConfig.mockResolvedValue(makeConfig("model-initial"));

    const first = renderHook(() => useGlobalConfig());
    const second = renderHook(() => useGlobalConfig());
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(first.result.current.config?.defaultModel).toBe("model-initial");
    expect(second.result.current.config?.defaultModel).toBe("model-initial");

    mocks.updateConfig.mockResolvedValueOnce({
      config: makeConfig("model-updated"),
    });
    mocks.getConfig.mockResolvedValue(makeConfig("model-updated"));
    const callsBefore = mocks.getConfig.mock.calls.length;

    await act(async () => {
      await first.result.current.update({ defaultModel: "model-updated" });
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(first.result.current.config?.defaultModel).toBe("model-updated");
    expect(second.result.current.config?.defaultModel).toBe("model-updated");
    // The updating instance does not refetch itself; the other one does.
    expect(mocks.getConfig.mock.calls.length).toBe(callsBefore + 1);
  });
});
