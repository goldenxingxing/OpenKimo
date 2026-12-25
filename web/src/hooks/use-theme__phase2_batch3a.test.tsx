import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resolveInitialTheme, THEME_STORAGE_KEY, useTheme } from "./use-theme";

// OCR fix phase2 batch3a (C0417): the inline script in index.html must pick the
// same theme as use-theme before first paint, so there is no dark-mode flash.

const INDEX_HTML = readFileSync(resolve(process.cwd(), "index.html"), "utf8");

function inlineThemeScript(): string {
  const scripts = [...INDEX_HTML.matchAll(/<script>([\s\S]*?)<\/script>/g)];
  const themeScript = scripts.find((match) => match[1].includes(THEME_STORAGE_KEY));
  if (!themeScript) throw new Error("index.html has no inline theme script");
  return themeScript[1] ?? "";
}

function installMatchMedia(prefersDark: boolean): void {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: query === "(prefers-color-scheme: dark)" ? prefersDark : false,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(() => false),
  }));
}

function runInlineScript(): void {
  // The script only touches window/document globals, exactly like a browser
  // would run it from <head>.
  new Function(inlineThemeScript())();
}

function resetDocument(): void {
  document.documentElement.classList.remove("dark");
  document.documentElement.style.colorScheme = "";
  window.localStorage.clear();
}

beforeEach(() => {
  resetDocument();
});

afterEach(() => {
  cleanup();
  resetDocument();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("theme pre-paint script (C0417)", () => {
  it("sits in <head> before the module entry script", () => {
    const headEnd = INDEX_HTML.indexOf("</head>");
    const scriptStart = INDEX_HTML.indexOf(inlineThemeScript());
    const moduleStart = INDEX_HTML.indexOf('<script type="module"');
    expect(scriptStart).toBeGreaterThan(-1);
    expect(scriptStart).toBeLessThan(headEnd);
    expect(scriptStart).toBeLessThan(moduleStart);
  });

  const storedCases: Array<string | null> = [null, "light", "dark", "system", "{bad}"];
  const schemeCases: boolean[] = [false, true];

  for (const stored of storedCases) {
    for (const prefersDark of schemeCases) {
      it(`matches use-theme for stored=${String(stored)} prefersDark=${prefersDark}`, () => {
        if (stored !== null) window.localStorage.setItem(THEME_STORAGE_KEY, stored);
        installMatchMedia(prefersDark);

        runInlineScript();
        const prePaintDark = document.documentElement.classList.contains("dark");
        const prePaintScheme = document.documentElement.style.colorScheme;

        resetDocument();
        if (stored !== null) window.localStorage.setItem(THEME_STORAGE_KEY, stored);
        installMatchMedia(prefersDark);
        const hook = renderHook(() => useTheme());
        const hookTheme = hook.result.current.theme;
        hook.unmount();

        const expected = resolveInitialTheme(stored, prefersDark);
        expect(hookTheme).toBe(expected);
        expect(prePaintDark).toBe(expected === "dark");
        expect(prePaintScheme).toBe(expected);
        expect(document.documentElement.classList.contains("dark")).toBe(
          expected === "dark",
        );
      });
    }
  }

  it("falls back to the system scheme when storage is blocked", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    installMatchMedia(true);

    expect(() => runInlineScript()).not.toThrow();
    expect(document.documentElement.classList.contains("dark")).toBe(true);
    expect(document.documentElement.style.colorScheme).toBe("dark");
  });

  it("uses the raw kimo-theme string, not a JSON-encoded value", () => {
    // A JSON-quoted value is not a valid preference in use-theme either.
    window.localStorage.setItem(THEME_STORAGE_KEY, '"dark"');
    installMatchMedia(false);

    runInlineScript();
    expect(document.documentElement.classList.contains("dark")).toBe(false);
    expect(resolveInitialTheme('"dark"', false)).toBe("light");
  });
});
