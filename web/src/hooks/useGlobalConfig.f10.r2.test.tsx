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
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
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

describe("useGlobalConfig request ordering", () => {
  it("R553 ignores an older refresh response that resolves after a newer one", async () => {
    const first = deferred<GlobalConfig>();
    const second = deferred<GlobalConfig>();
    mocks.getConfig
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);

    const { result } = renderHook(() => useGlobalConfig());
    expect(mocks.getConfig).toHaveBeenCalledTimes(1);

    let secondCall!: Promise<void>;
    act(() => {
      secondCall = result.current.refresh();
    });
    expect(mocks.getConfig).toHaveBeenCalledTimes(2);

    await act(async () => {
      second.resolve(makeConfig("model-new"));
      await secondCall;
    });
    expect(result.current.config?.defaultModel).toBe("model-new");
    expect(result.current.isLoading).toBe(false);

    await act(async () => {
      first.resolve(makeConfig("model-old"));
      await first.promise;
    });
    expect(result.current.config?.defaultModel).toBe("model-new");
    expect(result.current.isLoading).toBe(false);
  });

  it("R553 prevents an in-flight refresh from overwriting a completed update", async () => {
    const initial = deferred<GlobalConfig>();
    const pendingRefresh = deferred<GlobalConfig>();
    mocks.getConfig
      .mockReturnValueOnce(initial.promise)
      .mockReturnValueOnce(pendingRefresh.promise);

    const { result } = renderHook(() => useGlobalConfig());

    await act(async () => {
      initial.resolve(makeConfig("model-initial"));
      await initial.promise;
    });

    let refreshCall!: Promise<void>;
    act(() => {
      refreshCall = result.current.refresh();
    });
    mocks.updateConfig.mockResolvedValueOnce({
      config: makeConfig("model-updated"),
    });

    await act(async () => {
      await result.current.update({ defaultModel: "model-updated" });
    });
    expect(result.current.config?.defaultModel).toBe("model-updated");
    expect(result.current.isLoading).toBe(false);

    await act(async () => {
      pendingRefresh.resolve(makeConfig("model-stale"));
      await refreshCall;
    });
    expect(result.current.config?.defaultModel).toBe("model-updated");
    expect(result.current.isLoading).toBe(false);
  });
});
