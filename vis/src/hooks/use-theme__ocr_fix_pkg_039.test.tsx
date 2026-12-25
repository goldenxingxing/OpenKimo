// @vitest-environment jsdom
// @ts-ignore -- vitest is supplied by the external test runner (web/node_modules); vis has no vitest dep
import { act, createElement } from "react";
// @ts-ignore -- vitest is supplied by the external test runner (web/node_modules); vis has no vitest dep
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createRoot } from "react-dom/client";
import { useTheme } from "./use-theme";

type ThemeApi = ReturnType<typeof useTheme>;

let latest: ThemeApi | null = null;

function Probe() {
  latest = useTheme();
  return null;
}

function mount() {
  const host = document.createElement("div");
  document.body.appendChild(host);
  const root = createRoot(host);
  act(() => {
    root.render(createElement(Probe));
  });
  return {
    unmount: () => {
      act(() => root.unmount());
      host.remove();
    },
  };
}

function mockSystemTheme(dark: boolean): void {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: dark && query.includes("dark"),
    media: query,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
    addListener: () => undefined,
    removeListener: () => undefined,
    dispatchEvent: () => false,
  }));
}

beforeEach(() => {
  (globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT =
    true;
  localStorage.clear();
  document.documentElement.classList.remove("dark");
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("OCR fix pkg_039: useTheme", () => {
  it("C1477 does not persist the system-derived theme without a toggle", () => {
    mockSystemTheme(true);
    const view = mount();
    expect(latest?.theme).toBe("dark");
    expect(document.documentElement.classList.contains("dark")).toBe(true);
    expect(localStorage.getItem("vis-theme")).toBeNull();
    view.unmount();
  });

  it("C1477 persists the theme the user chose", () => {
    mockSystemTheme(false);
    const view = mount();
    act(() => latest?.toggleTheme());
    expect(latest?.theme).toBe("dark");
    expect(localStorage.getItem("vis-theme")).toBe("dark");
    expect(document.documentElement.classList.contains("dark")).toBe(true);
    view.unmount();
  });

  it("C0265 applies the stored theme as soon as the first render commits", () => {
    localStorage.setItem("vis-theme", "dark");
    const view = mount();
    expect(latest?.theme).toBe("dark");
    // A layout effect runs inside commit, before the browser paints.
    expect(document.documentElement.classList.contains("dark")).toBe(true);
    view.unmount();
  });
});
