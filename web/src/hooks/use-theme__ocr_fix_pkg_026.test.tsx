import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useTheme } from "./use-theme";

// OCR fix pkg_026 regressions for use-theme: shared store (C2203),
// overlapping transition ownership (C1791) and cleanup on sync failure (C1793).

type ChangeListener = (event: { matches: boolean }) => void;

type Deferred = {
  promise: Promise<void>;
  resolve: () => void;
  reject: (error?: unknown) => void;
};

function deferred(): Deferred {
  let resolve!: () => void;
  let reject!: (error?: unknown) => void;
  const promise = new Promise<void>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  promise.catch(() => undefined);
  return { promise, resolve, reject };
}

function installMatchMedia(prefersDark: boolean): ChangeListener[] {
  const changeListeners: ChangeListener[] = [];
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: query === "(prefers-reduced-motion: reduce)" ? false : prefersDark,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn((_type: string, listener: ChangeListener) => {
      if (query === "(prefers-color-scheme: dark)") changeListeners.push(listener);
    }),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(() => false),
  }));
  return changeListeners;
}

type FakeTransition = {
  ready: Promise<void>;
  finished: Promise<void>;
  readyDef: Deferred;
  finishedDef: Deferred;
  update: () => void;
};

function installViewTransition(
  factory: ((update: () => void) => FakeTransition) | (() => never),
): void {
  (document as unknown as { startViewTransition: unknown }).startViewTransition =
    vi.fn(factory);
}

function installAnimate(impl?: () => never): void {
  document.documentElement.animate = vi.fn(
    impl ?? (() => ({ finished: Promise.resolve() }) as unknown as Animation),
  ) as unknown as typeof document.documentElement.animate;
}

function makeTransition(update: () => void): FakeTransition {
  const readyDef = deferred();
  const finishedDef = deferred();
  return {
    ready: readyDef.promise,
    finished: finishedDef.promise,
    readyDef,
    finishedDef,
    update,
  };
}

describe("useTheme shared state (C2203)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    document.documentElement.classList.remove("dark");
    document.documentElement.removeAttribute("data-theme-switching");
    installMatchMedia(false);
    installAnimate();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    (document as unknown as { startViewTransition?: unknown }).startViewTransition = undefined;
  });

  it("propagates a change to every mounted instance", () => {
    const first = renderHook(() => useTheme());
    const second = renderHook(() => useTheme());

    act(() => first.result.current.setTheme("dark"));

    expect(second.result.current.theme).toBe("dark");
    expect(document.documentElement.classList.contains("dark")).toBe(true);
    expect(window.localStorage.getItem("kimo-theme")).toBe("dark");
  });

  it("keeps the explicit preference when the system theme changes", () => {
    const changeListeners = installMatchMedia(false);
    const toggle = renderHook(() => useTheme());
    act(() => toggle.result.current.setTheme("dark"));

    act(() => {
      for (const listener of changeListeners) listener({ matches: false });
    });

    expect(toggle.result.current.theme).toBe("dark");
    expect(document.documentElement.classList.contains("dark")).toBe(true);
    expect(window.localStorage.getItem("kimo-theme")).toBe("dark");
  });
});

describe("useTheme transition cleanup (C1791, C1793)", () => {
  let transitions: FakeTransition[];

  beforeEach(() => {
    transitions = [];
    window.localStorage.clear();
    document.documentElement.classList.remove("dark");
    document.documentElement.removeAttribute("data-theme-switching");
    installMatchMedia(false);
    installAnimate();
    installViewTransition((update: () => void) => {
      const transition = makeTransition(update);
      transitions.push(transition);
      return transition;
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    (document as unknown as { startViewTransition?: unknown }).startViewTransition = undefined;
  });

  it("does not let an older transition clear a newer switch", async () => {
    const toggle = renderHook(() => useTheme());

    const first = toggle.result.current.toggleThemeWithTransition();
    transitions[0].readyDef.resolve();
    await act(async () => {
      transitions[0].update();
    });
    await first;

    const second = toggle.result.current.toggleThemeWithTransition();
    transitions[1].readyDef.resolve();
    await second;
    expect(document.documentElement.getAttribute("data-theme-switching")).toBe("true");

    transitions[0].finishedDef.resolve();
    await Promise.resolve();
    await Promise.resolve();
    expect(document.documentElement.getAttribute("data-theme-switching")).toBe("true");

    transitions[1].finishedDef.resolve();
    await Promise.resolve();
    await Promise.resolve();
    expect(document.documentElement.hasAttribute("data-theme-switching")).toBe(false);
  });

  it("clears the switching attribute when startViewTransition throws", async () => {
    installViewTransition(() => {
      throw new DOMException("document is not active", "InvalidStateError");
    });
    const toggle = renderHook(() => useTheme());

    await expect(toggle.result.current.toggleThemeWithTransition()).rejects.toThrow(
      "document is not active",
    );

    expect(document.documentElement.hasAttribute("data-theme-switching")).toBe(false);
  });

  it("clears the switching attribute when animate throws", async () => {
    installAnimate(() => {
      throw new TypeError("unsupported pseudoElement");
    });
    const toggle = renderHook(() => useTheme());

    const pending = toggle.result.current.toggleThemeWithTransition();
    transitions[0].readyDef.resolve();

    await expect(pending).rejects.toThrow("unsupported pseudoElement");

    expect(document.documentElement.hasAttribute("data-theme-switching")).toBe(false);
    transitions[0].finishedDef.resolve();
    await Promise.resolve();
  });
});
