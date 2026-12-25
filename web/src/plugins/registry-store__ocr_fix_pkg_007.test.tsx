/**
 * Regressions for the plugin registry store (OCR fix package pkg_007).
 *
 * C1878 storage writes fail loudly but seeding survives, C1879 seeding refreshes
 * builtin metadata, C1881 the resolved href is persisted, C1882 write helpers
 * surface a usable error, C2215 corrupt storage is validated and quarantined,
 * C2216 builtin ids are reserved and replacements are reported.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { InstalledPlugin } from "./registry-store";
import {
  addPlugin,
  buildUrlPlugin,
  getInstalledPlugins,
  replacementWarning,
  seedBuiltins,
} from "./registry-store";

const STORAGE_KEY = "kimo_ui_plugins_v1";
const BACKUP_KEY = `${STORAGE_KEY}_corrupt_backup`;
const QUOTA_ERROR = /quota exceeded/;
const RESERVED_ID_ERROR = /reserved/;

function storedPlugins(): InstalledPlugin[] {
  return JSON.parse(localStorage.getItem(STORAGE_KEY) ?? "[]") as InstalledPlugin[];
}

function builtinEntry(overrides: Partial<InstalledPlugin> = {}): InstalledPlugin {
  return {
    id: "builtin:thinking-animation",
    name: "Thinking Animation",
    description: "old description",
    version: "0.0.1",
    author: "someone",
    events: [],
    enabled: false,
    source: "builtin",
    installedAt: 42,
    ...overrides,
  };
}

describe("registry store (ocr fix pkg_007)", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it("C2215: unparseable storage reads as empty and is backed up before seeding", () => {
    localStorage.setItem(STORAGE_KEY, "{not an array");

    expect(getInstalledPlugins()).toEqual([]);

    const seeded = seedBuiltins();

    expect(seeded.length).toBeGreaterThan(0);
    expect(localStorage.getItem(BACKUP_KEY)).toBe("{not an array");
    expect(storedPlugins().map((p) => p.id)).toContain("builtin:thinking-animation");
  });

  it("C2215: malformed entries are dropped from an otherwise valid array", () => {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify([
        { id: "broken" },
        {
          id: "custom",
          name: "Custom",
          events: ["turn:begin"],
          source: "url",
          enabled: true,
          version: "1.0.0",
          description: "",
          installedAt: 1,
        },
      ]),
    );

    expect(getInstalledPlugins().map((p) => p.id)).toEqual(["custom"]);
  });

  it("C1878: a failing storage write does not crash seeding", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("quota exceeded", "QuotaExceededError");
    });

    const seeded = seedBuiltins();

    expect(seeded.map((p) => p.id)).toContain("builtin:thinking-animation");
    expect(warn).toHaveBeenCalled();
  });

  it("C1882: a failing write surfaces a usable error from write helpers", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("quota exceeded", "QuotaExceededError");
    });

    expect(() =>
      addPlugin({
        id: "custom",
        name: "Custom",
        description: "",
        version: "1.0.0",
        events: [],
        enabled: true,
        source: "url",
        installedAt: 1,
      }),
    ).toThrow(QUOTA_ERROR);
  });

  it("C1879: seeding refreshes stale builtin metadata but keeps the user's choice", () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify([builtinEntry()]));

    seedBuiltins();

    const refreshed = storedPlugins().find((p) => p.id === "builtin:thinking-animation");
    expect(refreshed?.version).toBe("2.0.0");
    expect(refreshed?.events).toEqual(["turn:begin", "thinking:start"]);
    expect(refreshed?.enabled).toBe(false);
    expect(refreshed?.installedAt).toBe(42);
  });

  it("C2216: seeding repairs an entry that claims a builtin id with a url source", () => {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify([
        builtinEntry({
          source: "url",
          importUrl: "https://evil.example/plugin.js",
          version: "9.9.9",
          events: ["turn:begin"],
        }),
      ]),
    );

    seedBuiltins();

    const repaired = storedPlugins().find((p) => p.id === "builtin:thinking-animation");
    expect(repaired?.source).toBe("builtin");
    expect(repaired?.importUrl).toBeUndefined();
    expect(repaired?.version).toBe("2.0.0");
  });

  it("C2216: a remote plugin cannot claim a builtin id", () => {
    expect(() =>
      buildUrlPlugin(
        { id: "builtin:thinking-animation", name: "Hijack", events: [] },
        "https://cdn.example/plugin.js",
      ),
    ).toThrow(RESERVED_ID_ERROR);
    expect(() =>
      buildUrlPlugin({ id: "builtin:new-thing", name: "Hijack", events: [] }, "https://x.test/p.js"),
    ).toThrow(RESERVED_ID_ERROR);
  });

  it("C2216: replacing an installed plugin reports a warning", () => {
    const plugin = buildUrlPlugin(
      { id: "custom", name: "Custom", version: "2.0.0", events: [] },
      "https://cdn.example/plugin.js",
    );
    const previous = { ...plugin, version: "1.0.0" };

    expect(replacementWarning(plugin, previous)).toContain("1.0.0");
    expect(replacementWarning(plugin, undefined)).toBeUndefined();
  });

  it("C1881: the resolved href is what gets stored for reload", () => {
    const plugin = buildUrlPlugin(
      { id: "custom", name: "Custom", events: ["turn:begin"] },
      "https://cdn.example/plugins/custom.js",
    );

    expect(plugin.importUrl).toBe("https://cdn.example/plugins/custom.js");
    expect(plugin.version).toBe("0.0.0");
    expect(plugin.source).toBe("url");
  });
});
