import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { UserInfo } from "../lib/api/apis/AuthApi";
import { notifySessionExpired } from "../lib/session-expiry";
import { useAuth } from "./useAuth";

const mocks = vi.hoisted(() => ({
  getMe: vi.fn(),
  login: vi.fn(),
  logout: vi.fn(),
}));

vi.mock("../lib/api/apis/AuthApi", () => ({
  getMe: mocks.getMe,
  login: mocks.login,
  logout: mocks.logout,
}));

const USER: UserInfo = { user_id: "u1", username: "alice", role: "user" };

const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
};

beforeEach(() => {
  localStorage.clear();
  mocks.getMe.mockReset();
  mocks.login.mockReset();
  mocks.logout.mockReset().mockResolvedValue(undefined);
  Object.defineProperty(document, "visibilityState", {
    value: "visible",
    configurable: true,
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("useAuth session-expiry races", () => {
  it("R549 ignores a mount /me response that lands after session clear", async () => {
    localStorage.setItem("kimo_current_user", JSON.stringify(USER));
    const pending = deferred<UserInfo | null>();
    mocks.getMe.mockReturnValueOnce(pending.promise);

    const { result } = renderHook(() => useAuth());
    expect(result.current.currentUser).not.toBeNull();

    act(() => {
      notifySessionExpired();
    });
    expect(result.current.currentUser).toBeNull();

    await act(async () => {
      pending.resolve(USER);
      await pending.promise;
    });

    expect(result.current.currentUser).toBeNull();
    expect(localStorage.getItem("kimo_current_user")).toBeNull();
  });

  it("R549 ignores a revalidate /me response that lands after session clear", async () => {
    const base = 1_800_000_000_000;
    const nowSpy = vi.spyOn(Date, "now").mockReturnValue(base);
    mocks.getMe.mockResolvedValueOnce(USER);

    const { result } = renderHook(() => useAuth());
    await waitFor(() => expect(result.current.currentUser).not.toBeNull());

    const revalidatePending = deferred<UserInfo | null>();
    mocks.getMe.mockReturnValueOnce(revalidatePending.promise);
    nowSpy.mockReturnValue(base + 31_000);

    act(() => {
      window.dispatchEvent(new Event("focus"));
    });
    expect(mocks.getMe).toHaveBeenCalledTimes(2);

    act(() => {
      notifySessionExpired();
    });
    expect(result.current.currentUser).toBeNull();

    await act(async () => {
      revalidatePending.resolve(USER);
      await revalidatePending.promise;
    });

    expect(result.current.currentUser).toBeNull();
  });

  it("R549 ignores an in-flight revalidate after logout", async () => {
    const base = 1_800_000_000_000;
    const nowSpy = vi.spyOn(Date, "now").mockReturnValue(base);
    mocks.getMe.mockResolvedValueOnce(USER);

    const { result } = renderHook(() => useAuth());
    await waitFor(() => expect(result.current.currentUser).not.toBeNull());

    const revalidatePending = deferred<UserInfo | null>();
    mocks.getMe.mockReturnValueOnce(revalidatePending.promise);
    nowSpy.mockReturnValue(base + 31_000);

    act(() => {
      window.dispatchEvent(new Event("focus"));
    });

    await act(async () => {
      await result.current.logout();
    });

    await act(async () => {
      revalidatePending.resolve(USER);
      await revalidatePending.promise;
    });

    expect(result.current.currentUser).toBeNull();
  });
});
