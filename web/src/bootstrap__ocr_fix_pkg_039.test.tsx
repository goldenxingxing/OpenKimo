import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("react-dom/client", () => ({
  createRoot: () => ({ render: () => undefined }),
}));
vi.mock("./App.tsx", () => ({ default: () => null }));
vi.mock("./plugins", () => ({
  PluginSystemProvider: ({ children }: { children: unknown }) => children,
}));
vi.mock("./lib/session-expiry", () => ({ installSessionExpiryInterceptor: vi.fn() }));
vi.mock("./i18n", () => ({}));

const reload = vi.fn();

/** Dispatch an unhandledrejection the way a browser would for a stale chunk. */
function failDynamicImport(): Event {
  const event = new Event("unhandledrejection", { cancelable: true });
  Object.defineProperty(event, "reason", {
    value: new Error("Failed to fetch dynamically imported module: /assets/x.js"),
  });
  Object.defineProperty(event, "promise", { value: Promise.resolve() });
  window.dispatchEvent(event);
  return event;
}

beforeEach(async () => {
  vi.resetModules();
  reload.mockReset();
  sessionStorage.clear();
  vi.stubGlobal("location", { reload });
  document.body.innerHTML = '<div id="root"></div>';
  await import("./bootstrap");
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  document.body.innerHTML = "";
});

describe("OCR fix pkg_039: bootstrap dynamic import recovery", () => {
  it("C0274 still reloads once when sessionStorage is blocked", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("storage blocked");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("storage blocked");
    });

    expect(() => failDynamicImport()).not.toThrow();
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("C1494 leaves the rejection reported when no reload follows", () => {
    const first = failDynamicImport();
    expect(reload).toHaveBeenCalledTimes(1);
    expect(first.defaultPrevented).toBe(true);

    reload.mockClear();
    const second = failDynamicImport();
    expect(reload).not.toHaveBeenCalled();
    // The guard stopped the reload, so the error is not swallowed.
    expect(second.defaultPrevented).toBe(false);
  });
});
