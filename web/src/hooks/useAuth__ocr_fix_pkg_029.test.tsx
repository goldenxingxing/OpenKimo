import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { UserInfo } from "../lib/api/apis/AuthApi";
import { setAuthToken } from "../lib/auth";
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
const OTHER: UserInfo = { user_id: "u2", username: "bob", role: "user" };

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

describe("pkg_029 useAuth regressions", () => {
  it("C1794: signs out locally before a hung logout request settles", async () => {
    mocks.getMe.mockResolvedValueOnce(USER);
    const { result } = renderHook(() => useAuth());
    await waitFor(() => expect(result.current.currentUser).not.toBeNull());

    const hanging = deferred<void>();
    mocks.logout.mockReturnValueOnce(hanging.promise);

    let pending!: Promise<void>;
    act(() => {
      pending = result.current.logout();
    });

    // Local sign-out has happened even though the server call is still open.
    expect(result.current.currentUser).toBeNull();
    expect(localStorage.getItem("kimo_current_user")).toBeNull();

    await act(async () => {
      hanging.resolve();
      await pending;
    });
    expect(result.current.currentUser).toBeNull();
  });

  it("C1794: a focus revalidation during logout does not re-ask the server", async () => {
    const base = 1_800_000_000_000;
    vi.spyOn(Date, "now").mockReturnValue(base);
    mocks.getMe.mockResolvedValueOnce(USER);

    const { result } = renderHook(() => useAuth());
    await waitFor(() => expect(result.current.currentUser).not.toBeNull());

    const hanging = deferred<void>();
    mocks.logout.mockReturnValueOnce(hanging.promise);
    let pending!: Promise<void>;
    act(() => {
      pending = result.current.logout();
    });

    act(() => {
      window.dispatchEvent(new Event("focus"));
    });
    // Only the initial mount call; the logout bump suppressed revalidation.
    expect(mocks.getMe).toHaveBeenCalledTimes(1);

    await act(async () => {
      hanging.resolve();
      await pending;
    });
  });

  it("C1795: a /me started during a pending login cannot undo the login", async () => {
    const base = 1_800_000_000_000;
    const nowSpy = vi.spyOn(Date, "now").mockReturnValue(base);
    mocks.getMe.mockResolvedValueOnce(USER);

    const { result } = renderHook(() => useAuth());
    await waitFor(() => expect(result.current.currentUser?.username).toBe("alice"));

    const loginPending = deferred<UserInfo>();
    mocks.login.mockReturnValueOnce(loginPending.promise);
    let loginPromise!: Promise<void>;
    act(() => {
      loginPromise = result.current.login("bob", "pw");
    });

    // A focus revalidation sneaks in while the login request is pending.
    const revalidatePending = deferred<UserInfo | null>();
    mocks.getMe.mockReturnValueOnce(revalidatePending.promise);
    nowSpy.mockReturnValue(base + 31_000);
    act(() => {
      window.dispatchEvent(new Event("focus"));
    });
    expect(mocks.getMe).toHaveBeenCalledTimes(2);

    await act(async () => {
      loginPending.resolve(OTHER);
      await loginPromise;
    });
    expect(result.current.currentUser?.username).toBe("bob");

    // The stale /me answer arriving afterwards must be ignored.
    await act(async () => {
      revalidatePending.resolve(null);
      await revalidatePending.promise;
    });

    expect(result.current.currentUser?.username).toBe("bob");
  });

  it("C2204: logout and session expiry drop the stored Bearer token", async () => {
    mocks.getMe.mockResolvedValueOnce(USER);
    const { result } = renderHook(() => useAuth());
    await waitFor(() => expect(result.current.currentUser).not.toBeNull());

    setAuthToken("bearer-token");
    expect(localStorage.getItem("kimo_auth_token")).toBe("bearer-token");

    await act(async () => {
      await result.current.logout();
    });
    expect(localStorage.getItem("kimo_auth_token")).toBeNull();
    expect(localStorage.getItem("kimo_auth_token_ts")).toBeNull();

    act(() => {
      notifySessionExpired();
    });
    expect(localStorage.getItem("kimo_auth_token")).toBeNull();
  });

  it("C2204: session expiry drops a stored Bearer token", async () => {
    mocks.getMe.mockResolvedValueOnce(USER);
    const { result } = renderHook(() => useAuth());
    await waitFor(() => expect(result.current.currentUser).not.toBeNull());

    setAuthToken("bearer-token");
    act(() => {
      notifySessionExpired();
    });

    expect(localStorage.getItem("kimo_auth_token")).toBeNull();
    expect(result.current.currentUser).toBeNull();
  });
});
