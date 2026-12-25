import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useTheme } from "./use-theme";

const createMatchMedia = (matches: boolean) => () => ({
  matches,
  media: "(prefers-color-scheme: dark)",
  onchange: null,
  addListener: vi.fn(),
  removeListener: vi.fn(),
  addEventListener: vi.fn(),
  removeEventListener: vi.fn(),
  dispatchEvent: vi.fn(() => false),
});

describe("useTheme storage-blocked resilience (C48)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    document.documentElement.classList.remove("dark");
    vi.stubGlobal("matchMedia", createMatchMedia(false));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("still toggles and applies theme when localStorage.setItem throws SecurityError", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    const setItemSpy = vi
      .spyOn(Storage.prototype, "setItem")
      .mockImplementation(() => {
        throw new DOMException("blocked", "SecurityError");
      });

    const { result } = renderHook(() => useTheme());
    expect(result.current.theme).toBe("light");

    expect(() => {
      act(() => result.current.setTheme("dark"));
    }).not.toThrow();

    expect(result.current.theme).toBe("dark");
    expect(document.documentElement.classList.contains("dark")).toBe(true);
    expect(setItemSpy).toHaveBeenCalled();
  });

  it("mounts cleanly without a user preference when localStorage.removeItem throws SecurityError", () => {
    const removeItemSpy = vi
      .spyOn(Storage.prototype, "removeItem")
      .mockImplementation(() => {
        throw new DOMException("blocked", "SecurityError");
      });

    let hook: ReturnType<typeof useTheme> | undefined;
    expect(() => {
      const { result } = renderHook(() => useTheme());
      hook = result.current;
    }).not.toThrow();
    expect(hook?.theme).toBe("light");
    expect(removeItemSpy).toHaveBeenCalled();
  });
});
