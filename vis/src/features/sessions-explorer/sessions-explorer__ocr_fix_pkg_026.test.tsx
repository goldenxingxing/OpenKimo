// @vitest-environment jsdom
// @ts-ignore -- vitest is supplied by the external test runner (web/node_modules); vis has no vitest dep
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act } from "react";
import { createRoot } from "react-dom/client";
import type { SessionInfo } from "@/lib/api";
import { SessionsExplorer } from "./sessions-explorer";

// OCR fix pkg_026 regressions for the sessions explorer: group counts (C0223),
// trimmed search state (C0225), initial-load error state (C1416) and
// auto-expansion when nothing overflows (C1419).

const { listSessionsMock, importSessionMock } = vi.hoisted(() => ({
  listSessionsMock: vi.fn(),
  importSessionMock: vi.fn(),
}));

vi.mock("@/lib/api", async (importOriginal: () => Promise<typeof import("@/lib/api")>) => {
  const actual = await importOriginal();
  return { ...actual, listSessions: listSessionsMock, importSession: importSessionMock };
});

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let scrollHeightValue = 0;
let clientHeightValue = 0;
let savedScrollHeight: PropertyDescriptor | undefined;
let savedClientHeight: PropertyDescriptor | undefined;

let resizeCallbacks: Array<() => void> = [];

class FakeResizeObserver {
  constructor(callback: () => void) {
    resizeCallbacks.push(callback);
  }
  observe() {}
  unobserve() {}
  disconnect() {}
}

class FakeIntersectionObserver {
  root = null;
  rootMargin = "";
  thresholds: number[] = [];
  observe() {}
  unobserve() {}
  disconnect() {}
  takeRecords(): IntersectionObserverEntry[] {
    return [];
  }
}

function makeSession(index: number, workDir: string, lastUpdated: number): SessionInfo {
  const id = `s-${String(index).padStart(3, "0")}`;
  return {
    session_id: id,
    session_dir: `/sessions/${workDir}/${id}`,
    work_dir: workDir,
    work_dir_hash: `hash${index}`,
    title: id,
    last_updated: lastUpdated,
    has_wire: true,
    has_context: true,
    has_state: true,
    metadata: null,
    wire_size: 10,
    context_size: 10,
    state_size: 10,
    total_size: 30,
    turns: 1,
  };
}

function makeSessions(count: number, workDir: string, offset: number, baseTime = 0): SessionInfo[] {
  return Array.from({ length: count }, (_, i) =>
    makeSession(offset + i, workDir, baseTime + offset + i),
  );
}

async function flush(): Promise<void> {
  await act(async () => {
    await Promise.resolve();
  });
}

function renderExplorer(): { container: HTMLElement; unmount: () => void } {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(<SessionsExplorer onSelectSession={() => {}} />);
  });
  return {
    container,
    unmount: () => {
      act(() => root.unmount());
      container.remove();
    },
  };
}

function setSearch(container: HTMLElement, value: string): void {
  const input = container.querySelector("[data-session-search]") as HTMLInputElement;
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
  act(() => {
    setter?.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

function countTitles(text: string, count: number): number {
  let found = 0;
  for (let i = 0; i < count; i += 1) {
    if (text.includes(`s-${String(i).padStart(3, "0")}`)) found += 1;
  }
  return found;
}

describe("sessions explorer OCR fixes (pkg_026)", () => {
  beforeEach(() => {
    listSessionsMock.mockReset();
    importSessionMock.mockReset();
    resizeCallbacks = [];
    scrollHeightValue = 0;
    clientHeightValue = 0;
    savedScrollHeight = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "scrollHeight");
    savedClientHeight = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientHeight");
    Object.defineProperty(HTMLElement.prototype, "scrollHeight", {
      configurable: true,
      get: () => scrollHeightValue,
    });
    Object.defineProperty(HTMLElement.prototype, "clientHeight", {
      configurable: true,
      get: () => clientHeightValue,
    });
    vi.stubGlobal("ResizeObserver", FakeResizeObserver);
    vi.stubGlobal("IntersectionObserver", FakeIntersectionObserver);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    if (savedScrollHeight) {
      Object.defineProperty(HTMLElement.prototype, "scrollHeight", savedScrollHeight);
    } else {
      Reflect.deleteProperty(HTMLElement.prototype, "scrollHeight");
    }
    if (savedClientHeight) {
      Object.defineProperty(HTMLElement.prototype, "clientHeight", savedClientHeight);
    } else {
      Reflect.deleteProperty(HTMLElement.prototype, "clientHeight");
    }
  });

  it("shows the full project count in a group header (C0223)", async () => {
    scrollHeightValue = 5000;
    clientHeightValue = 500;
    const projectA = makeSessions(40, "/proj/a", 0, 1000);
    const projectB = makeSessions(3, "/proj/b", 100, 0);
    listSessionsMock.mockResolvedValue([...projectA, ...projectB]);

    const { container, unmount } = renderExplorer();
    await flush();

    const text = container.textContent ?? "";
    expect(text).toContain("(40)");
    expect(text).not.toContain("(30)");
    expect(text).toContain("(40 / 43)");
    unmount();
  });

  it("ignores a whitespace-only search (C0225)", async () => {
    scrollHeightValue = 5000;
    clientHeightValue = 500;
    listSessionsMock.mockResolvedValue(makeSessions(2, "/proj/a", 0));
    const { container, unmount } = renderExplorer();
    await flush();

    setSearch(container, "   ");
    await flush();

    const text = container.textContent ?? "";
    expect(text).toContain("s-000");
    expect(text).not.toContain("No sessions matching");
    unmount();
  });

  it("keeps the empty-state copy for a whitespace-only search on an empty list (C0225)", async () => {
    listSessionsMock.mockResolvedValue([]);
    const { container, unmount } = renderExplorer();
    await flush();

    setSearch(container, " ");
    await flush();

    const text = container.textContent ?? "";
    expect(text).toContain("No sessions found");
    expect(text).not.toContain("No sessions matching");
    unmount();
  });

  it("highlights matches for a pasted id with surrounding spaces (C0225)", async () => {
    scrollHeightValue = 5000;
    clientHeightValue = 500;
    listSessionsMock.mockResolvedValue(makeSessions(1, "/proj/a", 0));
    const { container, unmount } = renderExplorer();
    await flush();

    setSearch(container, "  s-000  ");
    await flush();

    const marks = Array.from(container.querySelectorAll("mark")).map((m) => m.textContent);
    expect(marks.length).toBeGreaterThan(0);
    expect(marks.every((m) => m === "s-000")).toBe(true);
    unmount();
  });

  it("shows an error state with retry when the initial load fails (C1416)", async () => {
    listSessionsMock.mockRejectedValueOnce(new Error("list boom"));
    const { container, unmount } = renderExplorer();
    await flush();

    let text = container.textContent ?? "";
    expect(text).toContain("Failed to load sessions");
    expect(text).toContain("list boom");
    expect(text).not.toContain("No sessions found");

    const retry = Array.from(container.querySelectorAll("button")).find(
      (b) => b.textContent === "Retry",
    );
    expect(retry).toBeDefined();

    listSessionsMock.mockResolvedValue(makeSessions(3, "/proj/a", 0));
    act(() => {
      retry?.click();
    });
    await flush();

    text = container.textContent ?? "";
    expect(text).not.toContain("Failed to load sessions");
    expect(text).toContain("s-000");
    unmount();
  });

  it("re-checks container fill when switching grouped layout (C1419)", async () => {
    scrollHeightValue = 5000;
    clientHeightValue = 500;
    const sessions = [
      ...makeSessions(25, "/proj/a", 0, 200),
      ...makeSessions(25, "/proj/b", 25, 100),
      ...makeSessions(25, "/proj/c", 50, 0),
    ];
    listSessionsMock.mockResolvedValue(sessions);
    const { container, unmount } = renderExplorer();
    await flush();
    expect(container.textContent ?? "").toContain("Loading more sessions");

    // The ungrouped layout fits without a scrollbar, so no scroll event can fire.
    scrollHeightValue = 100;
    const groupToggle = Array.from(container.querySelectorAll("button")).find(
      (b) => b.title === "Group by project",
    );
    expect(groupToggle).toBeDefined();
    act(() => {
      groupToggle?.click();
    });
    await flush();
    await flush();

    const text = container.textContent ?? "";
    expect(text).not.toContain("Loading more sessions");
    expect(countTitles(text, 75)).toBe(75);
    unmount();
  });

  it("re-checks container fill when content size changes (C1419)", async () => {
    scrollHeightValue = 5000;
    clientHeightValue = 500;
    const sessions = [
      ...makeSessions(25, "/proj/a", 0, 200),
      ...makeSessions(25, "/proj/b", 25, 100),
      ...makeSessions(25, "/proj/c", 50, 0),
    ];
    listSessionsMock.mockResolvedValue(sessions);
    const { container, unmount } = renderExplorer();
    await flush();
    expect(container.textContent ?? "").toContain("Loading more sessions");
    expect(resizeCallbacks.length).toBeGreaterThan(0);

    // Resizes (e.g. a collapsed group or a taller window) remove the scrollbar.
    scrollHeightValue = 100;
    await act(async () => {
      for (const callback of resizeCallbacks) callback();
    });
    await flush();
    await flush();

    const text = container.textContent ?? "";
    expect(text).not.toContain("Loading more sessions");
    expect(countTitles(text, 75)).toBe(75);
    unmount();
  });
});
